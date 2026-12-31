#!/usr/bin/env python3
"""運用リポジトリで動いている workflow が、雛形の更新に追いついているかを調べる。

上流の同期が更新するのは templates/operator/.github/workflows/ までで、実際に動く .github/workflows/ は
変わらない（運用側で変えてよいファイルなので、自動では上書きしない）。取り残しを次の 2 つで見つける。

  1. 雛形では消えたか変わった行が、動いている方に残っている
  2. --since <commit> から雛形に足された行が、動いている方に無い

運用側で足した行や、前から外してある行は報告しない。わざと残している行は報告されることがある。
見つけても終了コードは 0。直すかどうかは人が決める。
"""
import argparse
import pathlib
import subprocess
import sys

TEMPLATES = "templates/operator/.github/workflows"
DEPLOYED = ".github/workflows"


def git(*args):
    r = subprocess.run(["git", *args], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def lines(text):
    """比べる行の集合。空行・コメントだけの行・記号だけの行は除く"""
    out = set()
    for line in text.splitlines():
        line = line.strip().removeprefix("- ")  # 手順の並びの先頭かどうかの違いは見ない
        if line and not line.startswith("#") and any(c.isalnum() for c in line):
            out.add(line)
    return out


def drift(name, since):
    path = f"{TEMPLATES}/{name}"
    template = lines(pathlib.Path(path).read_text(encoding="utf-8"))
    deployed = lines(pathlib.Path(DEPLOYED, name).read_text(encoding="utf-8"))
    past = set()
    for rev in git("log", "--full-history", "--format=%H", "--", path).split():
        past |= lines(git("show", f"{rev}:{path}"))
    old = (past - template) & deployed
    new = (template - lines(git("show", f"{since}:{path}"))) - deployed if since else set()
    return sorted(old), sorted(new)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="同期する前の commit")
    args = ap.parse_args()
    if args.since and not git("rev-parse", "--verify", "-q", f"{args.since}^{{commit}}"):
        sys.exit(f"unknown commit: {args.since}")
    if git("rev-parse", "--is-shallow-repository").strip() == "true":
        print("履歴が浅い clone なので、古い行が残っていても見つからないことがあります（git fetch --unshallow）", file=sys.stderr)

    found = False
    for t in sorted(pathlib.Path(TEMPLATES).glob("*.yml")):
        if not pathlib.Path(DEPLOYED, t.name).is_file():
            continue  # 使っていない workflow
        old, new = drift(t.name, args.since)
        if not (old or new):
            continue
        if not found:
            print("動いている workflow が、雛形の更新に追いついていません。雛形と見比べて手で合わせてください。\n")
        found = True
        print(f"### {DEPLOYED}/{t.name}\n\n比べる: `diff {TEMPLATES}/{t.name} {DEPLOYED}/{t.name}`\n")
        for title, items in (("雛形では消えた行が残っている", old), ("雛形に足された行が無い", new)):
            if items:
                print(f"- {title}: {len(items)} 行")
                for i in items[:5]:
                    print(f"  - `{i[:120].replace('`', chr(39))}`")
                if len(items) > 5:
                    print(f"  - ほか {len(items) - 5} 行")
        print()


if __name__ == "__main__":
    main()
