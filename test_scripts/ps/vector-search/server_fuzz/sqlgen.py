# Copyright (c) 2026 Percona LLC
"""Structure-aware SQL generator for fuzzing the SQL layer around VECTOR columns and the HNSW index.

Every production wraps its text in a marked span  \\x01name\\x02 ... \\x03 , so a program (a list of statements) is a tree stored as plain text.
Mutation = pick a span, regenerate it from the SAME production (a subtree of the right type), or splice in a same-named span from another program.
strip() removes the marks to get executable SQL.

The schema the programs run against is built by SETUP (see server_fuzz.py): t1 (no index), t2 (vector key on v), t3 (vector key on w), columns
  id INT PK, v VECTOR(4) NOT NULL, w VECTOR(8) NULL, b VARBINARY(32), s VARCHAR(40), n INT, j JSON, d DOUBLE
Programs create more tables (c1..c4), views (w1, w2), routines (f1, p1), triggers; names are drawn from small pools so statements keep hitting each other's objects."""

import random
import re

OPEN, MID, CLOSE = "\x01", "\x02", "\x03"
MARK = re.compile("\x01[a-z_0-9]*\x02|\x03")
SPAN = re.compile("\x01([a-z_0-9]*)\x02|\x03")
TABLES = ["t1", "t2", "t3", "c1", "c2", "c3", "c4", "w1", "w2"]
BASE = ["t1", "t2", "t3"]
NEWT = ["c1", "c2", "c3", "c4"]
VCOLS = ["v", "w"]
METRICS = ["euclidean", "cosine", "dot"]
NUMS = [
    "0",
    "1",
    "-1",
    "0.5",
    "1e38",
    "-1e38",
    "3.4e38",
    "1e-45",
    "1e-40",
    "123456789",
    "0.1",
    "2",
    "-0.25",
    "65504",
    "7",
]
DIMS = [1, 2, 3, 4, 4, 4, 5, 8, 8, 9, 16, 100, 16383]


def strip(t):
    return MARK.sub("", t)


def spans(t):
    """[(start, end, name)] of every marked span, outermost first order not guaranteed"""
    out, st = [], []
    for m in SPAN.finditer(t):
        if m.group(1) is not None:
            st.append((m.start(), m.group(1)))
        elif st:
            s, n = st.pop()
            out.append((s, m.end(), n))
    return out


MC_RATE = 0.0  # share of generated programs that run on 2-3 connections and may restart / kill the server (server_fuzz.py --mc-rate)


class Gen:
    def __init__(self, rng, mc=False):
        self.r = rng
        self.mc = mc
        self.scope = [""]

    # ---- plumbing
    def span(self, name, text):
        return OPEN + name + MID + text + CLOSE

    def gen(self, name, d=3):
        return self.span(name, getattr(self, "g_" + name)(d))

    def pick(self, *alts):
        a = self.r.choice(alts)
        return a() if callable(a) else a

    def wpick(self, pairs):
        tot = sum(w for w, _ in pairs)
        x = self.r.uniform(0, tot)
        for w, a in pairs:
            x -= w
            if x <= 0:
                return a() if callable(a) else a
        return pairs[-1][1]() if callable(pairs[-1][1]) else pairs[-1][1]

    def chance(self, p):
        return self.r.random() < p

    def tbl(self, pool=None):
        return self.r.choice(pool or TABLES)

    # ---- literals
    def g_num(self, d):
        return self.r.choice(NUMS)

    def g_vlit(self, d):
        n = self.r.choice(DIMS)
        n = min(n, 40) if self.chance(0.9) else n
        vals = ",".join(
            self.r.choice(NUMS) if self.chance(0.4) else "%.3f" % self.r.uniform(-1, 1)
            for _ in range(n)
        )
        if self.chance(0.05):
            vals = self.pick(
                "", "1,", ",1", "1,,2", "a", "NaN", "inf", "1e999", "0x1p3", "1 2"
            )
        return "STRING_TO_VECTOR('[%s]')" % vals

    def g_str(self, d):
        if d <= 0:
            return self.pick("s", "'[1,2,3,4]'", "''", "'abc'", "NULL")
        return self.wpick(
            [
                (3, "s"),
                (2, "'[1,2,3,4]'"),
                (2, lambda: "VECTOR_TO_STRING(%s)" % self.gen("vec", d - 1)),
                (
                    1,
                    lambda: (
                        "CONCAT('[', %s, ']')"
                        % self.pick(
                            "n", "'1,2'", "REPEAT('1,', %d)" % self.r.randint(0, 9), "s"
                        )
                    ),
                ),
                (1, lambda: "CAST(%s AS CHAR)" % self.gen("vec", d - 1)),
                (1, "HEX(UNHEX('0000803f'))"),
                (1, "''"),
                (
                    1,
                    lambda: (
                        "SUBSTRING(%s, %d)"
                        % (self.gen("str", d - 1), self.r.randint(1, 9))
                    ),
                ),
            ]
        )

    # ---- vector-valued expressions
    def g_vec(self, d):
        def col():
            return self.r.choice(self.scope) + self.r.choice(VCOLS)

        if d <= 0:
            return self.wpick(
                [(5, col), (3, lambda: self.gen("vlit", 0)), (1, "NULL"), (1, "@v1")]
            )
        s = self.r
        return self.wpick(
            [
                (5, col),
                (4, lambda: self.gen("vlit", d - 1)),
                (1, "NULL"),
                (1, "@v1"),
                (
                    2,
                    lambda: (
                        "IF(%s, %s, %s)"
                        % (
                            self.gen("cond", d - 1),
                            self.gen("vec", d - 1),
                            self.gen("vec", d - 1),
                        )
                    ),
                ),
                (
                    2,
                    lambda: (
                        "CASE WHEN %s THEN %s WHEN %s THEN %s ELSE %s END"
                        % (
                            self.gen("cond", d - 1),
                            self.gen("vec", d - 1),
                            self.gen("cond", d - 1),
                            self.gen("vec", d - 1),
                            self.gen("vec", d - 1),
                        )
                    ),
                ),
                (
                    2,
                    lambda: (
                        "COALESCE(%s, %s)"
                        % (self.gen("vec", d - 1), self.gen("vec", d - 1))
                    ),
                ),
                (
                    1,
                    lambda: (
                        "IFNULL(%s, %s)"
                        % (self.gen("vec", d - 1), self.gen("vec", d - 1))
                    ),
                ),
                (
                    1,
                    lambda: (
                        "NULLIF(%s, %s)"
                        % (self.gen("vec", d - 1), self.gen("vec", d - 1))
                    ),
                ),
                (
                    1,
                    lambda: (
                        "%s(%s, %s)"
                        % (
                            s.choice(["GREATEST", "LEAST"]),
                            self.gen("vec", d - 1),
                            self.gen("vec", d - 1),
                        )
                    ),
                ),
                (2, lambda: "STRING_TO_VECTOR(%s)" % self.gen("str", d - 1)),
                (
                    1,
                    lambda: (
                        "(SELECT %s FROM %s ORDER BY id LIMIT 1)"
                        % (self.r.choice(VCOLS), self.tbl())
                    ),
                ),
                (1, lambda: "ANY_VALUE(%s)" % self.gen("vec", d - 1)),
                (
                    1,
                    lambda: (
                        "%s(%s) OVER (ORDER BY id)"
                        % (
                            s.choice(["FIRST_VALUE", "LAST_VALUE", "LAG", "LEAD"]),
                            self.gen("vec", d - 1),
                        )
                    ),
                ),
                (
                    1,
                    lambda: (
                        "%s(%s)" % (s.choice(["MIN", "MAX"]), self.gen("vec", d - 1))
                    ),
                ),
                (1, lambda: "f1(%s)" % self.gen("vec", d - 1)),
                (
                    1,
                    lambda: (
                        "CAST(%s AS %s)"
                        % (
                            self.pick(
                                "b",
                                "s",
                                "j",
                                "n",
                                "UNHEX('0000803f')",
                                "UNHEX('00000000')",
                                "''",
                            ),
                            self.pick("VECTOR", "VECTOR(4)", "BINARY", "JSON"),
                        )
                    ),
                ),
                (1, lambda: "CONVERT(%s USING utf8mb4)" % self.gen("vec", d - 1)),
                (1, lambda: "STRING_TO_VECTOR(j->>'$.v')"),
                (
                    1,
                    lambda: (
                        "STRING_TO_VECTOR(JSON_UNQUOTE(JSON_EXTRACT(%s, '$[0]')))"
                        % self.pick("j", "CAST(%s AS JSON)" % self.gen("str", d - 1))
                    ),
                ),
                (
                    1,
                    lambda: (
                        "%s(%s, %d, %s) OVER (PARTITION BY n ORDER BY id ROWS BETWEEN 1 PRECEDING AND 1 FOLLOWING)"
                        % (
                            s.choice(["LAG", "LEAD"]),
                            self.gen("vec", d - 1),
                            s.randint(0, 3),
                            self.gen("vlit", 0),
                        )
                    ),
                ),
                (1, lambda: "FIRST_VALUE(%s) OVER w" % self.gen("vec", d - 1)),
            ]
        )

    def g_cond(self, d):
        def vv():
            return "%s %s %s" % (
                self.gen("vec", d - 1),
                self.r.choice(["=", "<", ">", "<=>", "<>"]),
                self.gen("vec", d - 1),
            )

        if d <= 0:
            return self.pick("1", "0", "n > 1", "n IS NULL", "id < 3", "v IS NULL")
        return self.wpick(
            [
                (2, "n > 1"),
                (2, "id < 4"),
                (2, vv),
                (1, lambda: "%s IS NULL" % self.gen("vec", d - 1)),
                (
                    1,
                    lambda: (
                        "VECTOR_DIM(%s) = %s"
                        % (self.gen("vec", d - 1), self.r.choice(["4", "8", "0", "2"]))
                    ),
                ),
                (
                    1,
                    lambda: (
                        "%s AND %s" % (self.gen("cond", d - 1), self.gen("cond", d - 1))
                    ),
                ),
                (
                    1,
                    lambda: (
                        "%s OR %s" % (self.gen("cond", d - 1), self.gen("cond", d - 1))
                    ),
                ),
                (1, lambda: "NOT (%s)" % self.gen("cond", d - 1)),
                (
                    1,
                    lambda: (
                        "%s IN (%s, %s)"
                        % (
                            self.gen("vec", d - 1),
                            self.gen("vec", d - 1),
                            self.gen("vec", d - 1),
                        )
                    ),
                ),
                (
                    1,
                    lambda: (
                        "EXISTS (SELECT 1 FROM %s WHERE %s)"
                        % (self.tbl(), self.gen("cond", d - 1))
                    ),
                ),
                (
                    1,
                    lambda: (
                        "%s BETWEEN %s AND %s"
                        % (
                            self.gen("vec", d - 1),
                            self.gen("vec", d - 1),
                            self.gen("vec", d - 1),
                        )
                    ),
                ),
            ]
        )

    # ---- scalar expressions that consume vectors
    def g_scal(self, d):
        def v():
            return self.gen("vec", max(d - 1, 0))

        if d <= 0:
            return self.pick("n", "1", "id", "d", "NULL")
        return self.wpick(
            [
                (2, "n"),
                (1, "id"),
                (2, lambda: "VECTOR_DIM(%s)" % v()),
                (2, lambda: "LENGTH(%s)" % v()),
                (
                    3,
                    lambda: (
                        "DISTANCE(%s, %s, '%s')" % (v(), v(), self.r.choice(METRICS))
                    ),
                ),
                (2, lambda: "VECTOR_TO_STRING(%s)" % v()),
                (1, lambda: "HEX(%s)" % v()),
                (1, lambda: "CAST(%s AS CHAR)" % v()),
                (1, lambda: "CAST(%s AS JSON)" % v()),
                (1, lambda: "JSON_ARRAY(%s)" % v()),
                (1, lambda: "CRC32(%s)" % v()),
                (1, lambda: "COUNT(%s)" % v()),
                (1, lambda: "%s = %s" % (v(), v())),
                (1, lambda: "%s + 1" % self.gen("scal", d - 1)),
                (1, lambda: "MD5(%s)" % v()),
                (1, lambda: "JSON_OBJECT('k', %s)" % v()),
                (1, lambda: "ISNULL(%s)" % v()),
                (1, lambda: "CONCAT(%s, 'x')" % v()),
                (1, lambda: "BIT_LENGTH(%s)" % v()),
                (1, lambda: "JSON_EXTRACT(CAST(%s AS JSON), '$[0]')" % v()),
                (1, lambda: "JSON_ARRAYAGG(%s)" % v()),
                (1, lambda: "JSON_OBJECTAGG(id, %s)" % v()),
                (1, lambda: "GROUP_CONCAT(%s)" % v()),
                (1, lambda: "JSON_LENGTH(CAST(%s AS JSON))" % v()),
                (
                    1,
                    lambda: (
                        "(SELECT jt.x FROM JSON_TABLE(CAST(VECTOR_TO_STRING(%s) AS JSON), '$[*]' COLUMNS (x DOUBLE PATH '$')) jt LIMIT 1)"
                        % v()
                    ),
                ),
                (
                    1,
                    lambda: (
                        "NTH_VALUE(%s, 2) OVER (ORDER BY id ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING)"
                        % v()
                    ),
                ),
                (
                    1,
                    lambda: (
                        "SUM(VECTOR_DIM(%s)) OVER (PARTITION BY n ORDER BY id RANGE BETWEEN 1 PRECEDING AND CURRENT ROW)"
                        % v()
                    ),
                ),
            ]
        )

    def g_item(self, d):
        return self.wpick(
            [
                (3, lambda: self.gen("vec", d)),
                (2, lambda: self.gen("scal", d)),
                (1, "*"),
                (1, "id"),
                (1, lambda: self.gen("str", d)),
            ]
        )

    def g_items(self, d):
        n = self.r.choice([1, 1, 2, 2, 3, 4])
        out = []
        for i in range(n):
            it = self.gen("item", d)
            out.append(
                it
                if strip(it).strip() == "*" or self.chance(0.3)
                else "%s AS x%d" % (it, i)
            )
        return ", ".join(out)

    # ---- queries
    def g_src(self, d):
        t = self.tbl()
        if self.chance(0.55):
            self.scope = [""]
            return t
        if d > 0 and self.chance(0.25):
            self.scope = [""]
            return "(%s) AS dt" % self.gen("select", d - 1)
        if self.chance(0.5):
            self.scope = ["a.", "b."]
            return "%s a %s %s b ON %s" % (
                t,
                self.pick("JOIN", "LEFT JOIN", "CROSS JOIN", "JOIN"),
                self.tbl(),
                self.pick("a.id = b.id", "1", "a.n = b.n", "a.v = b.v"),
            )
        self.scope = ["a."]
        return "%s a" % t

    def hint(self):
        if not self.chance(0.25):
            return ""
        return self.pick(
            "/*+ NO_INDEX(%s vk) */ ",
            "/*+ INDEX(%s vk) */ ",
            "/*+ NO_ICP(%s) */ ",
            "/*+ NO_RANGE_OPTIMIZATION(%s) */ ",
            "/*+ SET_VAR(optimizer_switch='hypergraph_optimizer=on') */ ",
            "/*+ SET_VAR(optimizer_switch='hypergraph_optimizer=off') */ ",
            "/*+ MAX_EXECUTION_TIME(50) */ ",
            "/*+ SET_VAR(tmp_table_size=1024) */ ",
            "/*+ HASH_JOIN(a, b) */ ",
            "/*+ NO_BNL() */ ",
            "/*+ JOIN_ORDER(a, b) */ ",
            "/*+ SEMIJOIN(MATERIALIZATION) */ ",
            "/*+ NO_MERGE(dt) */ ",
            "/*+ SET_VAR(sort_buffer_size=32768) */ ",
        ).replace("%s", self.r.choice(BASE))

    def g_ann(self, d):
        col = self.r.choice(VCOLS)
        hint = self.pick(
            "",
            "",
            "",
            "FORCE INDEX (vk)",
            "USE INDEX (vk)",
            "IGNORE INDEX (vk)",
            "FORCE INDEX FOR ORDER BY (vk)",
            "FORCE INDEX FOR JOIN (vk)",
        )
        order = self.pick(
            "ORDER BY DISTANCE(%s, %s, '%s')"
            % (col, self.gen("vec", d - 1), self.r.choice(METRICS)),
            "ORDER BY DISTANCE(%s, %s, '%s') DESC"
            % (col, self.gen("vlit", 0), self.r.choice(METRICS)),
            "ORDER BY DISTANCE(%s, %s, '%s'), id"
            % (col, self.gen("vlit", 0), self.r.choice(METRICS)),
        )
        sel = self.pick(
            "id",
            "id, %s" % col,
            "id, DISTANCE(%s, %s, 'euclidean')" % (col, self.gen("vlit", 0)),
            "*",
            "id, VECTOR_TO_STRING(%s)" % col,
        )
        where = self.pick(
            "", "", "WHERE n > 0", "WHERE id < 5", "WHERE %s" % self.gen("cond", 1)
        )
        lock = self.pick(
            "",
            "",
            "",
            "",
            "FOR UPDATE",
            "FOR SHARE",
            "FOR UPDATE NOWAIT",
            "FOR UPDATE SKIP LOCKED",
            "FOR SHARE SKIP LOCKED",
            "LOCK IN SHARE MODE",
        )
        return "SELECT %s%s FROM %s %s %s %s LIMIT %s %s" % (
            self.hint(),
            sel,
            self.tbl(BASE + ["c1", "c2"]),
            hint,
            where,
            order,
            self.pick("1", "3", "5", "100", "0", "18446744073709551615"),
            lock,
        )

    def g_core(self, d):
        src = self.gen("src", d)
        items = self.gen("items", d)
        s = "SELECT %s%s%s FROM %s" % (
            self.hint(),
            self.pick("", "", "", "DISTINCT "),
            items,
            src,
        )
        if self.chance(0.4):
            s += " WHERE " + self.gen("cond", d - 1)
        if self.chance(0.2):
            s += " GROUP BY " + self.pick(
                "n", self.gen("vec", d - 1), "id", "n, %s" % self.gen("vec", d - 1)
            )
            if self.chance(0.3):
                s += " HAVING " + self.gen("cond", d - 1)
        if self.chance(0.3):
            s += " ORDER BY " + self.pick(
                self.gen("vec", d - 1),
                "id",
                "1",
                "DISTANCE(v, %s, 'euclidean')" % self.gen("vec", 0),
                "x0",
            )
        if self.chance(0.3):
            s += " LIMIT %s" % self.pick("1", "3", "100", "0", "2 OFFSET 1")
        return s

    def g_select(self, d):
        if d <= 0:
            return self.gen("core", 0)
        return self.wpick(
            [
                (6, lambda: self.gen("core", d)),
                (3, lambda: self.gen("ann", d)),
                (
                    3,
                    lambda: (
                        "(%s) %s (%s)"
                        % (
                            self.gen("core", d - 1),
                            self.pick(
                                "UNION",
                                "UNION ALL",
                                "UNION ALL",
                                "INTERSECT",
                                "EXCEPT",
                                "INTERSECT ALL",
                                "EXCEPT ALL",
                            ),
                            self.gen("core", d - 1),
                        )
                    ),
                ),
                (1, lambda: "WITH q AS (%s) SELECT * FROM q" % self.gen("core", d - 1)),
                (
                    1,
                    lambda: (
                        "WITH RECURSIVE q(n, x) AS (SELECT 1, %s UNION ALL SELECT n + 1, %s FROM q WHERE n < 3) SELECT * FROM q"
                        % (self.gen("vec", 1), self.gen("vec", 0))
                    ),
                ),
                (1, lambda: "SELECT %s FROM %s" % (self.gen("vec", d), self.tbl())),
                (
                    1,
                    lambda: (
                        "VALUES ROW(%s), ROW(%s)"
                        % (self.gen("vec", d - 1), self.gen("vec", d - 1))
                    ),
                ),
                (1, lambda: "TABLE %s" % self.tbl()),
            ]
        )

    # ---- DDL pieces
    def g_vtype(self, d):
        return (
            "VECTOR(%s)"
            % self.r.choice(
                ["1", "2", "3", "4", "4", "8", "8", "16", "100", "16383", "16384", "0"]
            )
            if self.chance(0.9)
            else self.pick("VECTOR", "VECTOR(-1)", "VECTOR(4.5)")
        )

    def g_type(self, d):
        return self.wpick(
            [
                (5, lambda: self.gen("vtype", d)),
                (2, "INT"),
                (1, lambda: "VARBINARY(%d)" % self.r.choice([4, 16, 32, 100])),
                (1, "BLOB"),
                (1, "JSON"),
                (1, "VARCHAR(40)"),
                (1, "TEXT"),
                (1, "DOUBLE"),
                (1, "DECIMAL(10,2)"),
                (1, "LONGBLOB"),
                (1, "BINARY(16)"),
                (1, "CHAR(8)"),
            ]
        )

    def g_coldef(self, d):
        name = self.pick("v", "w", "b", "s", "n", "x", "g", "id2")
        s = "%s %s" % (name, self.gen("type", d))
        s += self.pick("", " NOT NULL", " NULL", "")
        if self.chance(0.2):
            s += " DEFAULT (%s)" % self.gen("vec", 1)
        if self.chance(0.15):
            s += " GENERATED ALWAYS AS (%s) %s" % (
                self.gen("vec", d - 1),
                self.pick("VIRTUAL", "STORED"),
            )
        if self.chance(0.05):
            s += " COMMENT 'c'"
        return s

    def g_key(self, d):
        col = self.r.choice(
            ["v", "v", "v", "w"]
        )  # an index needs a VECTOR NOT NULL column; w is nullable in most tables
        return self.wpick(
            [
                (
                    4,
                    lambda: (
                        "VECTOR KEY vk (%s) TYPE hnsw (M = %s%s)"
                        % (
                            col,
                            self.r.choice(["2", "4", "8", "16", "100", "0", "65"]),
                            self.pick(
                                "",
                                ", metric = cosine",
                                ", metric = dot",
                                ", metric = euclidean",
                            ),
                        )
                    ),
                ),
                (1, lambda: "VECTOR KEY vk2 (%s)" % col),
                (1, lambda: "KEY k1 (%s)" % self.pick("n", "b(8)", "v", "s(5)", "w")),
                (1, lambda: "UNIQUE KEY u1 (%s)" % self.pick("n", "v", "w", "id2")),
                (1, lambda: "FULLTEXT KEY ft (s)"),
                (
                    1,
                    lambda: (
                        "KEY fk ((%s))"
                        % self.pick(
                            "n + 1", "VECTOR_DIM(v)", "LENGTH(b)", "VECTOR_TO_STRING(v)"
                        )
                    ),
                ),
                (1, lambda: "CHECK (%s)" % self.gen("cond", 1)),
            ]
        )

    def g_tdef(self, d):
        cols = ["id BIGINT UNSIGNED PRIMARY KEY"] + [
            self.gen("coldef", d) for _ in range(self.r.randint(1, 4))
        ]
        names = [c.split()[0] for c in cols]
        if len(set(names)) != len(names):
            cols = cols[:1] + ["v VECTOR(4) NOT NULL"]
        keys = [self.gen("key", d) for _ in range(self.r.choice([0, 1, 1, 2]))]
        opt = self.pick(
            "",
            "",
            "",
            " ENGINE=InnoDB ROW_FORMAT=%s"
            % self.r.choice(["DYNAMIC", "COMPACT", "COMPRESSED", "REDUNDANT"]),
            " ENGINE=%s" % self.r.choice(["MyISAM", "CSV", "ARCHIVE", "BLACKHOLE"]),
            " PARTITION BY HASH(id) PARTITIONS 2",
            " PARTITION BY KEY() PARTITIONS 2",
            " CHARSET=latin1",
            " ROW_FORMAT=DYNAMIC KEY_BLOCK_SIZE=4",
        )
        return "(%s)%s" % (", ".join(cols + keys), opt)

    def g_alter_spec(self, d):
        col = self.pick("v", "w", "b", "s", "n", "x")
        return self.wpick(
            [
                (3, lambda: "ADD COLUMN %s" % self.gen("coldef", d)),
                (3, lambda: "MODIFY COLUMN %s" % self.gen("coldef", d)),
                (2, lambda: "CHANGE COLUMN %s %s" % (col, self.gen("coldef", d))),
                (1, lambda: "DROP COLUMN %s" % col),
                (3, lambda: "ADD %s" % self.gen("key", d)),
                (2, lambda: "DROP KEY %s" % self.pick("vk", "k1", "u1", "vk2")),
                (
                    1,
                    lambda: (
                        "ALTER COLUMN %s SET DEFAULT (%s)" % (col, self.gen("vec", 1))
                    ),
                ),
                (1, lambda: "ALTER COLUMN %s DROP DEFAULT" % col),
                (1, lambda: "RENAME COLUMN %s TO %s" % (col, self.pick("v", "w", "z"))),
                (1, "ENGINE=InnoDB"),
                (1, "FORCE"),
                (1, lambda: "ENGINE=%s" % self.pick("MyISAM", "ARCHIVE", "BLACKHOLE")),
                (1, "CONVERT TO CHARACTER SET latin1"),
                (
                    1,
                    lambda: (
                        "ALTER INDEX %s %s"
                        % (self.pick("vk", "k1"), self.pick("INVISIBLE", "VISIBLE"))
                    ),
                ),
                (
                    1,
                    lambda: (
                        "ADD PARTITION (PARTITION p9 VALUES LESS THAN (%d))"
                        % self.r.randint(1, 100)
                    ),
                ),
                (1, "PARTITION BY HASH(id) PARTITIONS 3"),
                (1, "REMOVE PARTITIONING"),
                (1, lambda: "ADD CONSTRAINT CHECK (%s)" % self.gen("cond", 1)),
                (1, lambda: "RENAME TO %s" % self.tbl(NEWT)),
            ]
        )

    # ---- statements
    def g_stmt(self, d):
        self.scope = [""]
        S = self.r

        def T(p=None):
            return self.tbl(p)

        if self.chance(0.25):
            return self.extra_stmt(d)
        return self.wpick(
            [
                (14, lambda: self.gen("select", d)),
                (
                    6,
                    lambda: (
                        "CREATE %sTABLE %s %s"
                        % (
                            self.pick("", "", "TEMPORARY "),
                            T(NEWT),
                            self.gen("tdef", d),
                        )
                    ),
                ),
                (
                    8,
                    lambda: (
                        "CREATE %sTABLE %s %s AS %s"
                        % (
                            self.pick("", "TEMPORARY "),
                            T(NEWT),
                            self.pick("", "", "(%s)" % self.gen("coldef", 1)),
                            self.gen("select", d),
                        )
                    ),
                ),
                (
                    3,
                    lambda: (
                        "CREATE %sTABLE %s %s"
                        % (self.pick("", "TEMPORARY "), T(NEWT), "LIKE " + T())
                    ),
                ),
                (
                    4,
                    lambda: (
                        "CREATE %sVIEW %s AS %s"
                        % (
                            self.pick("", "OR REPLACE "),
                            self.pick("w1", "w2"),
                            self.gen("select", d),
                        )
                    ),
                ),
                (
                    10,
                    lambda: (
                        "ALTER TABLE %s %s%s"
                        % (
                            T(BASE + NEWT),
                            ", ".join(
                                self.gen("alter_spec", d)
                                for _ in range(S.choice([1, 1, 2]))
                            ),
                            self.pick(
                                "",
                                "",
                                ", ALGORITHM=INSTANT",
                                ", ALGORITHM=INPLACE",
                                ", ALGORITHM=COPY",
                                ", LOCK=NONE",
                                ", ALGORITHM=INPLACE, LOCK=NONE",
                            ),
                        )
                    ),
                ),
                (9, lambda: self.insert_values(d)),
                (
                    5,
                    lambda: (
                        "INSERT %sINTO %s %s %s"
                        % (
                            self.pick("", "IGNORE "),
                            T(BASE + NEWT),
                            self.pick("", "(id, v)", "(id, v, w)", "(v)"),
                            self.gen("select", d),
                        )
                    ),
                ),
                (
                    3,
                    lambda: (
                        "INSERT INTO %s (id, v) VALUES (%d, %s) ON DUPLICATE KEY UPDATE v = %s"
                        % (
                            T(BASE),
                            S.randint(1, 8),
                            self.gen("vlit", 0),
                            self.gen("vec", d),
                        )
                    ),
                ),
                (
                    2,
                    lambda: (
                        "REPLACE INTO %s (id, v) VALUES (%d, %s)"
                        % (T(BASE), S.randint(1, 30), self.gen("vec", d))
                    ),
                ),
                (
                    7,
                    lambda: (
                        "UPDATE %s%s SET %s = %s%s%s"
                        % (
                            self.pick("", "IGNORE "),
                            T(BASE + NEWT),
                            self.pick("v", "w"),
                            self.gen("vec", d),
                            self.pick(
                                "", " WHERE id < 4", " WHERE %s" % self.gen("cond", 1)
                            ),
                            self.pick("", "", " ORDER BY id LIMIT 2"),
                        )
                    ),
                ),
                (
                    1,
                    lambda: (
                        "UPDATE %s a JOIN %s b ON a.id = b.id SET a.v = %s"
                        % (T(BASE), T(BASE), self.gen("vec", 1))
                    ),
                ),
                (
                    4,
                    lambda: (
                        "DELETE FROM %s%s"
                        % (
                            T(BASE + NEWT),
                            self.pick(
                                "",
                                " WHERE id > 5",
                                " WHERE %s" % self.gen("cond", 1),
                                " ORDER BY DISTANCE(v, %s, 'euclidean') LIMIT 2"
                                % self.gen("vlit", 0),
                            ),
                        )
                    ),
                ),
                (1, lambda: "TRUNCATE TABLE %s" % T(BASE + NEWT)),
                (
                    3,
                    lambda: (
                        "%s TABLE %s"
                        % (
                            self.pick(
                                "OPTIMIZE",
                                "ANALYZE",
                                "CHECK",
                                "REPAIR",
                                "OPTIMIZE NO_WRITE_TO_BINLOG",
                            ),
                            T(),
                        )
                    ),
                ),
                (
                    1,
                    lambda: (
                        "ANALYZE TABLE %s UPDATE HISTOGRAM ON %s"
                        % (T(BASE), self.pick("n", "v", "s"))
                    ),
                ),
                (2, lambda: "SHOW CREATE TABLE %s" % T()),
                (
                    1,
                    lambda: (
                        "DROP %sTABLE IF EXISTS %s"
                        % (self.pick("", "TEMPORARY "), T(NEWT))
                    ),
                ),
                (1, lambda: "DROP VIEW IF EXISTS %s" % self.pick("w1", "w2")),
                (1, lambda: "RENAME TABLE %s TO %s" % (T(NEWT), T(NEWT))),
                (1, "FLUSH TABLES"),
                (
                    3,
                    lambda: (
                        "SET @v1 = %s"
                        % self.pick(
                            lambda: self.gen("vlit", 0),
                            lambda: (
                                "(SELECT %s FROM %s ORDER BY id LIMIT 1)"
                                % (self.r.choice(VCOLS), self.tbl(BASE))
                            ),
                            lambda: (
                                "IFNULL(%s, %s)"
                                % (self.gen("vlit", 0), self.gen("vlit", 0))
                            ),
                        )
                    ),
                ),
                (
                    2,
                    lambda: (
                        "SET SESSION %s"
                        % self.pick(
                            "tmp_table_size = 1024",
                            "max_heap_table_size = 16384",
                            "internal_tmp_mem_storage_engine = %s"
                            % S.choice(["TempTable", "MEMORY"]),
                            "optimizer_switch = '%s=%s'"
                            % (
                                S.choice(
                                    [
                                        "hypergraph_optimizer",
                                        "hypergraph_optimizer",
                                        "derived_merge",
                                        "index_merge",
                                        "condition_fanout_filter",
                                        "use_index_extensions",
                                        "hash_join",
                                        "subquery_to_derived",
                                        "prefer_ordering_index",
                                        "skip_scan",
                                        "derived_condition_pushdown",
                                        "block_nested_loop",
                                    ]
                                ),
                                S.choice(["on", "off"]),
                            ),
                            "sql_mode = '%s'"
                            % S.choice(
                                [
                                    "",
                                    "STRICT_ALL_TABLES",
                                    "ANSI",
                                    "TRADITIONAL",
                                    "ONLY_FULL_GROUP_BY",
                                    "NO_ZERO_DATE,STRICT_TRANS_TABLES",
                                    "PAD_CHAR_TO_FULL_LENGTH",
                                ]
                            ),
                            "innodb_hnsw_ef_search = %s"
                            % S.choice(["0", "1", "10", "1000", "100000"]),
                            "big_tables = 1",
                            "sort_buffer_size = 32768",
                            "max_sort_length = 4",
                            "sql_select_limit = 2",
                            "optimizer_trace = 'enabled=on'",
                            "use_secondary_engine = OFF",
                            "default_tmp_storage_engine = %s"
                            % S.choice(["InnoDB", "MyISAM"]),
                            "cte_max_recursion_depth = 10",
                            "transaction_isolation = '%s'"
                            % S.choice(
                                [
                                    "READ-COMMITTED",
                                    "SERIALIZABLE",
                                    "REPEATABLE-READ",
                                    "READ-UNCOMMITTED",
                                ]
                            ),
                        )
                    ),
                ),
                (
                    3,
                    lambda: S.choice(
                        [
                            "BEGIN",
                            "COMMIT",
                            "ROLLBACK",
                            "SAVEPOINT sp",
                            "ROLLBACK TO SAVEPOINT sp",
                            "START TRANSACTION WITH CONSISTENT SNAPSHOT",
                            "SET autocommit = 0",
                            "SET autocommit = 1",
                        ]
                    ),
                ),
                (
                    3,
                    lambda: (
                        "PREPARE p1 FROM '%s'"
                        % self.gen("select", d).replace("'", "''").replace("\\", "\\\\")
                    ),
                ),
                (2, lambda: "EXECUTE p1"),
                (1, "DEALLOCATE PREPARE p1"),
                (
                    2,
                    lambda: (
                        "CREATE FUNCTION f1(a %s) RETURNS %s DETERMINISTIC RETURN %s"
                        % (
                            self.gen("vtype", 1),
                            self.pick(lambda: self.gen("vtype", 1), "INT", "BLOB"),
                            self.pick(
                                "a", "NULL", lambda: self.gen("vec", 1), "VECTOR_DIM(a)"
                            ),
                        )
                    ),
                ),
                (
                    1,
                    lambda: (
                        "CREATE PROCEDURE p1(IN a %s) BEGIN %s; END"
                        % (self.gen("vtype", 1), self.gen("select", 1))
                    ),
                ),
                (1, "CALL p1(NULL)"),
                (1, lambda: "CALL p1(%s)" % self.gen("vlit", 0)),
                (
                    2,
                    lambda: (
                        "CREATE TRIGGER tg1 BEFORE INSERT ON %s FOR EACH ROW SET NEW.%s = %s"
                        % (T(BASE + NEWT), self.pick("v", "w"), self.gen("vec", d))
                    ),
                ),
                (
                    1,
                    lambda: (
                        "CREATE TRIGGER tg1 AFTER %s ON %s FOR EACH ROW SET @v1 = %s"
                        % (
                            self.pick("INSERT", "UPDATE", "DELETE"),
                            T(BASE + NEWT),
                            self.pick("NEW.v", "OLD.v", "NEW.w"),
                        )
                    ),
                ),
                (1, "DROP FUNCTION IF EXISTS f1"),
                (1, "DROP PROCEDURE IF EXISTS p1"),
                (1, "DROP TRIGGER IF EXISTS tg1"),
                (
                    1,
                    lambda: "LOCK TABLES %s %s" % (T(BASE), self.pick("READ", "WRITE")),
                ),
                (1, "UNLOCK TABLES"),
                (
                    1,
                    lambda: (
                        "SELECT * FROM information_schema.columns WHERE table_schema = 'fz' AND data_type = 'vector'"
                    ),
                ),
                (
                    1,
                    lambda: (
                        "EXPLAIN FORMAT=%s %s"
                        % (
                            self.pick("TRADITIONAL", "JSON", "TREE"),
                            self.gen("select", d),
                        )
                    ),
                ),
                (
                    1,
                    lambda: (
                        "SELECT %s INTO @v1 FROM %s LIMIT 1"
                        % (self.pick("v", "w"), T(BASE))
                    ),
                ),
                (
                    1,
                    lambda: (
                        "SELECT %s INTO DUMPFILE '{FZ}/dump%d'"
                        % (self.gen("vec", 1), S.randint(0, 3))
                    ),
                ),
            ]
        )

    def extra_stmt(self, d):
        S = self.r
        T = self.tbl

        def newc():
            return S.choice(NEWT)

        def ann():
            return self.gen("vlit", 0)

        return self.wpick(
            [
                # --- foreign keys into / out of vector tables
                (
                    4,
                    lambda: (
                        "CREATE TABLE %s (id BIGINT UNSIGNED PRIMARY KEY, pid BIGINT UNSIGNED, v VECTOR(4) NOT NULL, VECTOR KEY vk (v) TYPE hnsw (M = 4), FOREIGN KEY (pid) REFERENCES %s (id) ON DELETE %s ON UPDATE %s)"
                        % (
                            newc(),
                            T(BASE),
                            S.choice(
                                [
                                    "SET NULL",
                                    "SET NULL",
                                    "RESTRICT",
                                    "NO ACTION",
                                    "CASCADE",
                                ]
                            ),
                            S.choice(["SET NULL", "SET NULL", "RESTRICT", "CASCADE"]),
                        )
                    ),
                ),  # CASCADE + vector key is refused by design (ER 1235): kept rare
                (
                    2,
                    lambda: (
                        "ALTER TABLE %s ADD FOREIGN KEY (%s) REFERENCES %s (id) ON DELETE %s"
                        % (
                            T(BASE + NEWT),
                            S.choice(["id", "n"]),
                            T(BASE),
                            S.choice(["CASCADE", "SET NULL"]),
                        )
                    ),
                ),
                (
                    3,
                    lambda: "DELETE FROM %s WHERE id < %d" % (T(BASE), S.randint(1, 6)),
                ),
                (
                    2,
                    lambda: (
                        "UPDATE %s SET id = id + %d WHERE id < %d"
                        % (T(BASE), S.randint(1, 100), S.randint(1, 5))
                    ),
                ),
                # --- partitioned tables (vector key + partitioning may be refused: that is part of the test)
                (
                    4,
                    lambda: (
                        "CREATE TABLE %s (id BIGINT UNSIGNED PRIMARY KEY, v VECTOR(4) NOT NULL%s) %s"
                        % (
                            newc(),
                            S.choice(
                                [
                                    "",
                                    ", VECTOR KEY vk (v) TYPE hnsw (M = 4)",
                                    ", VECTOR KEY vk (v) TYPE hnsw (M = 4)",
                                ]
                            ),
                            S.choice(
                                [
                                    "PARTITION BY HASH(id) PARTITIONS 3",
                                    "PARTITION BY KEY() PARTITIONS 2",
                                    "PARTITION BY RANGE (id) (PARTITION p0 VALUES LESS THAN (4), PARTITION p1 VALUES LESS THAN MAXVALUE)",
                                    "PARTITION BY LIST (id) (PARTITION p0 VALUES IN (1,2,3), PARTITION p1 VALUES IN (4,5,6))",
                                    "PARTITION BY LINEAR HASH(id) PARTITIONS 4",
                                ]
                            ),
                        )
                    ),
                ),
                (
                    3,
                    lambda: (
                        "ALTER TABLE %s %s"
                        % (
                            T(BASE + NEWT),
                            S.choice(
                                [
                                    "TRUNCATE PARTITION p0",
                                    "TRUNCATE PARTITION ALL",
                                    "DROP PARTITION p0",
                                    "ANALYZE PARTITION p0",
                                    "OPTIMIZE PARTITION p0",
                                    "REBUILD PARTITION p0",
                                    "CHECK PARTITION p0",
                                    "REORGANIZE PARTITION p0 INTO (PARTITION p0 VALUES LESS THAN (2), PARTITION pz VALUES LESS THAN (4))",
                                    "COALESCE PARTITION 1",
                                    "ADD PARTITION PARTITIONS 1",
                                    "EXCHANGE PARTITION p0 WITH TABLE %s" % newc(),
                                ]
                            ),
                        )
                    ),
                ),
                (
                    2,
                    lambda: (
                        "SELECT id, VECTOR_TO_STRING(v) FROM %s PARTITION (%s)"
                        % (T(BASE + NEWT), S.choice(["p0", "p1", "p0, p1"]))
                    ),
                ),
                # --- file based loading
                (
                    5,
                    lambda: (
                        "LOAD DATA INFILE '{FZ}/load%d.csv' %s INTO TABLE %s FIELDS TERMINATED BY ';' (id, @x) SET %s = %s"
                        % (
                            S.randint(0, 3),
                            S.choice(["", "", "IGNORE", "REPLACE"]),
                            T(BASE + NEWT),
                            S.choice(["v", "w"]),
                            S.choice(
                                [
                                    "STRING_TO_VECTOR(@x)",
                                    "STRING_TO_VECTOR(@x)",
                                    "NULLIF(STRING_TO_VECTOR(@x), STRING_TO_VECTOR('[0,0,0,0]'))",
                                    "IF(@x LIKE '[%', STRING_TO_VECTOR(@x), NULL)",
                                ]
                            ),
                        )
                    ),
                ),
                (
                    2,
                    lambda: (
                        "LOAD DATA INFILE '{FZ}/load%d.csv' %s INTO TABLE %s FIELDS TERMINATED BY ';' (id, %s)"
                        % (
                            S.randint(0, 3),
                            S.choice(["", "IGNORE"]),
                            T(BASE + NEWT),
                            S.choice(["v", "w"]),
                        )
                    ),
                ),
                (
                    3,
                    lambda: (
                        "SELECT id, %s FROM %s INTO OUTFILE '{FZ}/out%d' FIELDS TERMINATED BY ';'"
                        % (
                            S.choice(
                                ["VECTOR_TO_STRING(v)", "v", "VECTOR_TO_STRING(w)"]
                            ),
                            T(BASE + NEWT),
                            S.randint(0, 2),
                        )
                    ),
                ),
                (
                    3,
                    lambda: (
                        "LOAD DATA INFILE '{FZ}/out%d' INTO TABLE %s FIELDS TERMINATED BY ';' (id, @x) SET v = STRING_TO_VECTOR(@x)"
                        % (S.randint(0, 2), T(BASE + NEWT))
                    ),
                ),
                # --- low-level read paths
                (3, lambda: "HANDLER %s OPEN" % T(BASE + NEWT)),
                (
                    4,
                    lambda: (
                        "HANDLER %s READ %s"
                        % (
                            T(BASE + NEWT),
                            S.choice(
                                [
                                    "FIRST",
                                    "NEXT",
                                    "LAST",
                                    "PRIMARY FIRST",
                                    "PRIMARY NEXT",
                                    "vk FIRST",
                                    "vk NEXT",
                                    "PRIMARY = (3)",
                                    "PRIMARY >= (2) LIMIT 2",
                                ]
                            ),
                        )
                    ),
                ),
                (2, lambda: "HANDLER %s CLOSE" % T(BASE + NEWT)),
                # --- XA
                (
                    3,
                    lambda: (
                        "XA %s"
                        % S.choice(
                            [
                                "START 'x1'",
                                "END 'x1'",
                                "PREPARE 'x1'",
                                "COMMIT 'x1'",
                                "ROLLBACK 'x1'",
                                "COMMIT 'x1' ONE PHASE",
                                "RECOVER",
                                "START 'x1' JOIN",
                                "START 'x1' RESUME",
                            ]
                        )
                    ),
                ),
                # --- locking reads and DML mixed with them (locking-read area)
                (
                    3,
                    lambda: (
                        "SELECT id FROM %s FORCE INDEX (vk) ORDER BY DISTANCE(v, %s, '%s') LIMIT %d FOR UPDATE %s"
                        % (
                            T(["t2", "c2", "t1"]),
                            ann(),
                            S.choice(METRICS),
                            S.randint(1, 5),
                            S.choice(["", "NOWAIT", "SKIP LOCKED"]),
                        )
                    ),
                ),
                (
                    2,
                    lambda: (
                        "SELECT * FROM %s WHERE id < %d FOR %s OF %s"
                        % (
                            T(BASE),
                            S.randint(1, 8),
                            S.choice(["UPDATE", "SHARE"]),
                            T(BASE),
                        )
                        if False
                        else "SELECT * FROM %s WHERE id < %d FOR %s"
                        % (T(BASE), S.randint(1, 8), S.choice(["UPDATE", "SHARE"]))
                    ),
                ),
                (
                    2,
                    lambda: (
                        "SET SESSION optimizer_switch = 'hypergraph_optimizer=%s'"
                        % S.choice(["on", "on", "off"])
                    ),
                ),
                (
                    2,
                    lambda: (
                        "SET SESSION %s = %s"
                        % (
                            S.choice(
                                [
                                    "innodb_parallel_read_threads",
                                    "innodb_hnsw_ef_search",
                                    "innodb_ddl_threads",
                                    "innodb_ddl_buffer_size",
                                ]
                            ),
                            S.choice(["1", "2", "4", "64", "1000"]),
                        )
                    ),
                ),
            ]
        )

    def insert_values(self, d):
        cols = self.pick("v", "w", "v, w")
        vals = ", ".join(
            self.gen("vec", d if "," not in cols else 1) for _ in cols.split(",")
        )
        return "INSERT %sINTO %s (id, %s) VALUES (%d, %s)" % (
            self.pick("", "", "IGNORE "),
            self.tbl(BASE + NEWT),
            cols,
            self.r.randint(1, 30),
            vals,
        )

    def g_ctl(self, d):
        return self.wpick(
            [(3, "-- BARRIER"), (2, "-- RESTART"), (2, "-- KILL9"), (3, "-- KILL9 MID")]
        )

    def g_prog(self, d):
        if not self.mc:
            n = self.r.randint(2, 9)
            return "\n;;\n".join(self.gen("stmt", d) for _ in range(n))
        k = self.r.choice([2, 2, 3])
        n = self.r.randint(5, 14)
        parts = []  # statements tagged /*cN*/ run on connection N; `-- CTL` lines are control steps
        for _ in range(n):
            parts.append(
                self.gen("ctl", d)
                if self.chance(0.07)
                else "/*c%d*/ %s" % (self.r.randint(1, k), self.gen("stmt", d))
            )
        return "\n;;\n".join(parts)


def new_program(rng, depth=3, mc=None):
    if mc is None:
        mc = rng.random() < MC_RATE
    return Gen(rng, mc).gen("prog", depth)


def to_mc(rng, prog):
    """spread an ordinary program over 2-3 connections and sprinkle in control steps (BARRIER / RESTART / KILL9), so old single-connection seeds also exercise concurrency"""
    k = rng.choice([2, 2, 3])
    out = []
    for p in prog.split("\n;;\n"):
        if not p.strip():
            continue
        out.append("/*c%d*/ %s" % (rng.randint(1, k), p))
        if rng.random() < 0.08:
            out.append(Gen(rng).gen("ctl", 1))
    return "\n;;\n".join(out)


def mutate(rng, prog, others=()):
    """one structural mutation of a marked program"""
    g = Gen(rng)
    sp = spans(prog)
    r = rng.random()
    stmts = [s for s in sp if s[2] == "stmt"]
    if r < 0.12 and stmts:  # delete a statement
        a, b, _ = rng.choice(stmts)
        out = prog[:a] + prog[b:]
        return re.sub("\n;;\n(\n;;\n)+", "\n;;\n", out)
    if r < 0.30:  # insert a new statement
        parts = prog.split("\n;;\n")
        if "/*c" in prog:
            new = (
                g.gen("ctl", 1)
                if rng.random() < 0.08
                else "/*c%d*/ %s" % (rng.randint(1, 3), g.gen("stmt", 3))
            )
        else:
            new = g.gen("stmt", 3)
        parts.insert(rng.randint(0, len(parts)), new)
        return "\n;;\n".join(parts[:16])
    if r < 0.34 and "/*c" in prog:  # move a statement to another connection
        tags = list(re.finditer(r"/\*c\d\*/", prog))
        if tags:
            t = rng.choice(tags)
            return prog[: t.start()] + "/*c%d*/" % rng.randint(1, 3) + prog[t.end() :]
    if r < 0.38 and stmts:  # duplicate a statement
        a, b, _ = rng.choice(stmts)
        return prog[:b] + "\n;;\n" + prog[a:b] + prog[b:]
    if r < 0.48 and others:  # splice a same-named span from another program
        a, b, n = rng.choice(sp) if sp else (0, 0, "prog")
        cand = [s for s in spans(rng.choice(others)) if s[2] == n]
        if cand and sp:
            o = rng.choice(others)
            c = [s for s in spans(o) if s[2] == n]
            if c:
                x, y, _ = rng.choice(c)
                return prog[:a] + o[x:y] + prog[b:]
    if r < 0.58:  # tweak a literal
        nums = list(re.finditer(r"\b\d+\b", strip(prog)))
        return prog if not nums else _tweak_digits(rng, prog)
    inner = [s for s in sp if s[2] != "prog"]  # regenerate a subtree
    if not inner:
        return new_program(rng)
    a, b, n = rng.choice(inner)
    if n in ("stmt", "select", "core", "src"):
        g.scope = [""]
    return prog[:a] + g.gen(n, rng.randint(1, 3)) + prog[b:]


def _tweak_digits(rng, prog):
    ms = list(re.finditer(r"(?<![\x01-\x03a-z_])\d+(?![\x01-\x03a-z_])", prog))
    if not ms:
        return prog
    m = rng.choice(ms)
    v = int(m.group())
    nv = rng.choice(
        [
            0,
            1,
            v + 1,
            max(v - 1, 0),
            v * 2,
            16383,
            16384,
            65535,
            2**31,
            2**32,
            4294967295,
            4294967296,
        ]
    )
    return prog[: m.start()] + str(nv) + prog[m.end() :]


if __name__ == "__main__":
    import sys

    rng = random.Random(int(sys.argv[1]) if len(sys.argv) > 1 else 1)
    p = new_program(rng)
    print(strip(p))
    print("-----")
    for _ in range(5):
        p = mutate(rng, p, [new_program(rng)])
    print(strip(p))
