"""ヘテムルにSSH接続し、WP-CLIで既存記事の本文だけを部分置換する（ローカルPCで実行）。

タイトル・画像・WP上で手動修正した箇所には触れず、パッチファイルに書いた
「古い文 → 新しい文」の置換だけを行う。

準備（初回のみ）:
    pip install paramiko

実行（リポジトリのルートで）:
    python -m skapa.ssh_patch --patch skapa/patches/20261203_stale_fix.json --host ホスト名 --user ユーザー名
    python -m skapa.ssh_patch --patch ... --host ... --user ... --mode apply

パスワードは実行時に入力を求める（画面に表示されない）。
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import shlex
import sys
from pathlib import Path

DRAFTS = Path(__file__).resolve().parent / "drafts"
SITE_HOST = "skyperfectv.heteml.net"


class Remote:
    def __init__(self, host: str, user: str, port: int, password: str):
        try:
            import paramiko
        except ImportError:
            sys.exit("paramiko が必要です。先に `pip install paramiko` を実行してください。")
        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.client.connect(host, port=port, username=user, password=password,
                            timeout=20, allow_agent=False, look_for_keys=False)

    def run(self, command: str, *, stdin: str | None = None, check: bool = True) -> tuple[int, str, str]:
        chan_in, chan_out, chan_err = self.client.exec_command(command, timeout=120)
        if stdin is not None:
            chan_in.write(stdin.encode("utf-8"))
            chan_in.channel.shutdown_write()
        out = chan_out.read().decode("utf-8", errors="replace")
        err = chan_err.read().decode("utf-8", errors="replace")
        code = chan_out.channel.recv_exit_status()
        if check and code != 0:
            raise RuntimeError(f"リモートコマンド失敗 (exit {code}): {command}\n{err.strip()}")
        return code, out, err

    def close(self) -> None:
        self.client.close()


def detect_wp_cli(r: Remote, override: str | None) -> str:
    if override:
        return override
    for cand in ("wp", "php ~/bin/wp-cli.phar"):
        if r.run(f"{cand} --version", check=False)[0] == 0:
            return cand
    print("[ssh_patch] WP-CLI が見つからないため ~/bin/wp-cli.phar を導入します")
    r.run("mkdir -p ~/bin && curl -fsSL -o ~/bin/wp-cli.phar "
          "https://raw.githubusercontent.com/wp-cli/builds/gh-pages/phar/wp-cli.phar")
    cand = "php ~/bin/wp-cli.phar"
    code, _, err = r.run(f"{cand} --version", check=False)
    if code != 0:
        raise RuntimeError(f"WP-CLI を起動できません（PHPのバージョンを確認してください）:\n{err.strip()}")
    return cand


def detect_wp_path(r: Remote, wp: str, override: str | None) -> str:
    if override:
        return override
    _, out, _ = r.run("find ~/web -maxdepth 4 -name wp-config.php 2>/dev/null", check=False)
    dirs = [p.rsplit("/", 1)[0] for p in out.split()]
    if not dirs:
        raise RuntimeError("~/web 配下に wp-config.php が見つかりません。--wp-path で指定してください")
    for d in dirs:
        _, home, _ = r.run(f"cd {shlex.quote(d)} && {wp} option get home --skip-plugins --skip-themes", check=False)
        if SITE_HOST in home:
            return d
    raise RuntimeError(f"{SITE_HOST} のWordPressを特定できません。候補: {dirs}（--wp-path で指定してください）")


def load_post_id(slug: str) -> int:
    state = DRAFTS / slug / "wp_post_id.json"
    if not state.exists():
        raise RuntimeError("wp_post_id.json がないため投稿IDが分かりません")
    return int(json.loads(state.read_text(encoding="utf-8"))["id"])


def patch_post(r: Remote, wp_cmd: str, slug: str, pairs: list[dict], apply: bool) -> int:
    """見つからなかった置換の件数を返す。"""
    post_id = load_post_id(slug)
    get = f"{wp_cmd} post get {post_id} --skip-plugins --skip-themes --field="
    title = r.run(get + "post_title")[1].strip()
    content = r.run(get + "post_content")[1]
    if content.endswith("\n"):
        content = content[:-1]
    original = content

    not_found = 0
    print(f"\n■ {slug}（ID {post_id}）「{title}」")
    for pair in pairs:
        old, new = pair["old"], pair["new"]
        n = content.count(old)
        if n:
            content = content.replace(old, new)
            print(f"  [置換 ×{n}] {old[:60]}")
        elif new in content:
            print(f"  [適用済み] {old[:60]}")
        else:
            not_found += 1
            print(f"  [見つからない] {old[:60]}")

    if content == original:
        print("  → 変更なし")
    elif not apply:
        print("  → 確認のみ（まだ更新していません）")
    else:
        r.run(f"{wp_cmd} post update {post_id} -", stdin=content)
        after = r.run(get + "post_content")[1]
        bad = [p["new"][:30] for p in pairs if p["old"] in original and p["new"] not in after]
        print("  → 本文を更新しました" + (f"（反映を確認できない置換: {bad}）" if bad else ""))
    return not_found


def main() -> int:
    ap = argparse.ArgumentParser(description="ヘテムルのWordPress記事本文をSSH＋WP-CLIで部分置換する")
    ap.add_argument("--patch", required=True, help="パッチファイル（JSON）")
    ap.add_argument("--host", required=True, help="SSHサーバー名")
    ap.add_argument("--user", required=True, help="SSHユーザー名")
    ap.add_argument("--port", type=int, default=2222)
    ap.add_argument("--mode", choices=["dry-run", "apply"], default="dry-run",
                    help="dry-run=確認のみ（既定） / apply=実際に更新")
    ap.add_argument("--only", default="", help="カンマ区切りで対象スラッグを限定")
    ap.add_argument("--wp-path", help="WordPressのディレクトリ（省略時は自動検出）")
    ap.add_argument("--wp-cli", help="WP-CLIのコマンド（省略時は自動検出）")
    args = ap.parse_args()

    patch = json.loads(Path(args.patch).read_text(encoding="utf-8"))
    only = {s for s in args.only.split(",") if s}
    posts = {k: v for k, v in patch["posts"].items() if not only or k in only}

    password = os.environ.get("HETEML_SSH_PASSWORD") or getpass.getpass("SSHパスワード: ")
    r = Remote(args.host, args.user, args.port, password)
    try:
        print(f"[ssh_patch] パッチ: {args.patch} / モード: {args.mode} / 対象 {len(posts)} 記事")
        wp = detect_wp_cli(r, args.wp_cli)
        path = detect_wp_path(r, wp, args.wp_path)
        wp_cmd = f"cd {shlex.quote(path)} && {wp}"
        print(f"[ssh_patch] WP-CLI: {wp} / WordPress: {path}")

        summary = []
        for slug, pairs in posts.items():
            try:
                summary.append((slug, patch_post(r, wp_cmd, slug, pairs, args.mode == "apply")))
            except RuntimeError as e:
                print(f"\n■ {slug}: エラー {e}")
                summary.append((slug, -1))
    finally:
        r.close()

    print("\n[ssh_patch] まとめ")
    for slug, nf in summary:
        print(f"  {slug}: " + ("エラー" if nf < 0 else ("OK" if nf == 0 else f"要確認（見つからない置換 {nf}件）")))
    return 1 if any(nf < 0 for _, nf in summary) else 0


if __name__ == "__main__":
    sys.exit(main())
