#!/usr/bin/env python3
# Copyright (c) 2026 Percona LLC
"""Automatic mutation test of vector_fuzz: generate mechanical mutants of vector_distance.cc and vector_conversion.cc, build each as its own fuzzer binary and
require the fuzzer to find it. A survivor is either a gap in the oracles or an equivalent mutant (judge by reading the diff).

    auto_mutants.py list                       # count the sites per kind
    auto_mutants.py run [--n 60] [--secs 60] [--jobs 4] [--seed 1] [--only id,id]

Mutation operators (applied to code lines only, no comments, no preprocessor lines):
  rel     < <= > >= == !=   -> the neighbouring relation (< <-> <=, > <-> >=, == <-> !=), only when written with spaces around it
  arith   + - *             -> - + +     (spaces around)
  logic   && ||             -> || &&
  const   integer literal n -> n+1 (and n-1 when n > 1), standalone literals only
Regions: vector_distance.cc lines 140-424 (accumulate, reduce, finish, kernels) and 565-595 (entry points); vector_conversion.cc whole file.
A mutant is KILLED when the fuzzer prints NEW FINDING within --secs on any target of its file (distance: distance; conversion: parse and format)."""

import argparse
import concurrent.futures as cf
import json
import os
import random
import re
import shutil
import subprocess
import time

HERE = os.path.dirname(os.path.abspath(__file__))
S = os.environ["PS_SRC"]  # Percona Server source tree
BD = os.environ["PS_BLD"]  # build directory of that tree
REGIONS = {
    "vector_distance.cc": [(140, 424), (565, 595)],
    "vector_conversion.cc": [(1, 10000)],
}
TARGETS = {
    "vector_distance.cc": ["distance"],
    "vector_conversion.cc": ["parse", "format"],
}
TMP = "/tmp/vf_auto"


def code_lines(text, ranges):
    """yield (lineno, line) for lines that are code: not inside /* */, not // only, not preprocessor"""
    inblock = False
    for no, line in enumerate(text.split("\n"), start=1):
        if not any(a <= no <= b for a, b in ranges):
            continue
        s = line
        if inblock:
            if "*/" in s:
                inblock = False
                s = s.split("*/", 1)[1]
            else:
                continue
        if "/*" in s and "*/" not in s.split("/*", 1)[1]:
            inblock = True
            s = s.split("/*", 1)[0]
        s = re.sub(r"/\*.*?\*/", " ", s)
        s = s.split("//", 1)[0]
        if not s.strip() or s.lstrip().startswith("#"):
            continue
        yield no, line, s


OPS = [
    ("rel", r" <= ", " < "),
    ("rel", r" < ", " <= "),
    ("rel", r" >= ", " > "),
    ("rel", r" > ", " >= "),
    ("rel", r" == ", " != "),
    ("rel", r" != ", " == "),
    ("arith", r" \+ ", " - "),
    ("arith", r" - ", " + "),
    ("arith", r" \* ", " + "),
    ("logic", r" && ", " || "),
    ("logic", r" \|\| ", " && "),
]


def sites(fname):
    text = open(S + "/vector-common/" + fname).read()
    out = []
    for no, line, code in code_lines(text, REGIONS[fname]):
        for kind, pat, rep in OPS:
            for m in re.finditer(pat, code):
                if (
                    kind == "rel"
                    and pat.strip() in ("<", ">")
                    and re.search(
                        r"[A-Za-z_0-9]<|>[A-Za-z_0-9(:]",
                        code[max(0, m.start() - 1) : m.end() + 1],
                    )
                ):
                    continue
                out.append((fname, no, kind, m.start(), m.group(0), rep))
        for m in re.finditer(r"(?<![\w.\"'])(\d+)(?![\w.\"'])", code):
            n = int(m.group(1))
            if "template" in code or "[" in code[max(0, m.start() - 1) : m.start()]:
                continue
            out.append((fname, no, "const", m.start(), m.group(0), str(n + 1)))
            if n > 1:
                out.append((fname, no, "const", m.start(), m.group(0), str(n - 1)))
    return out


def make(site):
    fname, no, kind, col, old, new = site
    text = open(S + "/vector-common/" + fname).read().split("\n")
    line = text[no - 1]
    if line[col : col + len(old)] != old:
        return None
    text[no - 1] = line[:col] + new + line[col + len(old) :]
    return "\n".join(text), "%s:%d %s %r -> %r | %s" % (
        fname,
        no,
        kind,
        old.strip(),
        new.strip(),
        line.strip()[:90],
    )


def build_and_run(mid, site, secs):
    fname = site[0]
    M = "%s/%s" % (TMP, mid)
    shutil.rmtree(M, ignore_errors=True)
    os.makedirs(M + "/vector-common")
    for f in os.listdir(S + "/vector-common"):
        shutil.copy(S + "/vector-common/" + f, M + "/vector-common/" + f)
    mutated = make(site)
    if mutated is None:
        return {"id": mid, "status": "stale-site"}
    open(M + "/vector-common/" + fname, "w").write(mutated[0])
    INC = [
        "-I" + M,
        "-I" + S,
        "-I" + S + "/include",
        "-I" + S + "/sql",
        "-I" + BD,
        "-I" + BD + "/include",
        "-I" + S + "/extra/unordered_dense/unordered_dense-4.4.0/include",
    ]
    BASE = [
        "-std=c++20",
        "-O1",
        "-g",
        "-fno-omit-frame-pointer",
        "-fsanitize=address,undefined",
        "-fno-sanitize-recover=undefined",
        "-fsanitize-coverage=trace-pc",
    ]
    if fname == "vector_distance.cc":
        cc = subprocess.run(
            ["g++"]
            + BASE
            + ["-ffp-contract=off"]
            + INC
            + ["-c", M + "/vector-common/vector_distance.cc", "-o", M + "/vd.o"],
            check=False,
            capture_output=True,
            text=True,
            cwd=HERE,
        )
        shutil.copy(HERE + "/vc.o", M + "/vc.o")
    else:
        cc = subprocess.run(
            ["g++"]
            + BASE
            + INC
            + ["-c", M + "/vector-common/vector_conversion.cc", "-o", M + "/vc.o"],
            check=False,
            capture_output=True,
            text=True,
            cwd=HERE,
        )
        shutil.copy(HERE + "/vd.o", M + "/vd.o")
    if cc.returncode != 0:
        return {"id": mid, "status": "build-failed", "desc": mutated[1]}
    ln = subprocess.run(
        [
            "g++",
            "-fsanitize=address,undefined",
            HERE + "/vf.o",
            M + "/vc.o",
            M + "/vd.o",
            HERE + "/ss.o",
            "-o",
            M + "/vector_fuzz",
            BD + "/archive_output_directory/libmysys.a",
            BD + "/archive_output_directory/libstrings.a",
            BD + "/archive_output_directory/libmytime.a",
            "-lpthread",
            "-ldl",
            "-lrt",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if ln.returncode != 0:
        return {"id": mid, "status": "link-failed", "desc": mutated[1]}
    killed_by = None
    t0 = time.time()
    for tgt in TARGETS[fname]:
        out_dir = "%s/out_%s" % (M, tgt)
        try:
            p = subprocess.run(
                [
                    M + "/vector_fuzz",
                    "-T",
                    tgt,
                    "-o",
                    out_dir,
                    "-s",
                    "%s/seeds_%s" % (HERE, tgt),
                    "-n",
                    str(secs),
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=secs + 60,
                cwd=HERE,
            )
            if "NEW FINDING" in p.stdout + p.stderr:
                killed_by = tgt
                break
        except subprocess.TimeoutExpired:
            killed_by = tgt + " (hang)"
            break
    shutil.rmtree(M, ignore_errors=True)
    return {
        "id": mid,
        "status": "killed" if killed_by else "SURVIVED",
        "by": killed_by,
        "desc": mutated[1],
        "seconds": round(time.time() - t0),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["list", "run"])
    ap.add_argument("--n", type=int, default=60)
    ap.add_argument("--secs", type=int, default=60)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    allsites = {f: sites(f) for f in REGIONS}
    if a.cmd == "list":
        for f, ss in allsites.items():
            kinds = {}
            for s in ss:
                kinds[s[2]] = kinds.get(s[2], 0) + 1
            print(f, len(ss), kinds)
        return
    rng = random.Random(a.seed)
    chosen = []
    pool = [s for ss in allsites.values() for s in ss]
    rng.shuffle(pool)
    per_kind = {}
    for s in pool:  # stratified: no kind takes more than half of the sample
        if per_kind.get(s[2], 0) < max(1, a.n // 2) and len(chosen) < a.n:
            chosen.append(s)
            per_kind[s[2]] = per_kind.get(s[2], 0) + 1
    chosen = [("m%03d" % i, s) for i, s in enumerate(chosen)]
    if a.only:
        chosen = [c for c in chosen if c[0] in a.only.split(",")]
    resf = open(HERE + "/auto_mutants_results.jsonl", "a")
    results = []
    with cf.ThreadPoolExecutor(a.jobs) as ex:
        futs = [ex.submit(build_and_run, mid, s, a.secs) for mid, s in chosen]
        for f in cf.as_completed(futs):
            r = f.result()
            results.append(r)
            resf.write(json.dumps(r) + "\n")
            resf.flush()
            print(
                "%-5s %-10s %s %s"
                % (r["id"], r["status"], r.get("by") or "", r.get("desc", "")),
                flush=True,
            )
    valid = [r for r in results if r["status"] in ("killed", "SURVIVED")]
    k = sum(1 for r in valid if r["status"] == "killed")
    print(
        "\n%d mutants built and run: %d killed, %d survived (%d did not build)"
        % (len(valid), k, len(valid) - k, len(results) - len(valid))
    )


if __name__ == "__main__":
    main()
