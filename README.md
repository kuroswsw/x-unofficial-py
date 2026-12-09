# x-unofficial (Python)

[X の Web API](https://x.com/i/api) 用の**非公式** Python クライアントです。
[sibling repo `x-unofficial-ts`](https://github.com/kuroswsw/x-unofficial-ts) の
TypeScript `XWebClient` の Python ポートで、**stdlib のみ・依存なし**（Python 3.9+）。

> ⚠️ **注意**
> - X 社とは無関係の非公式ライブラリです。API は予告なく変わります。
> - 自動化は X の利用規約に抵触し、アカウントが凍結される可能性があります。自己責任で、自分のアカウントにだけ使ってください。
> - スパム・大量アカウント運用・スクレイピングには使わないでください。

## インストール

```bash
pip install x-unofficial          # PyPI
# または
pip install git+https://github.com/kuroswsw/x-unofficial-py.git
```

## セットアップ（セッションとオペレーション）

Web クライアントを使うには 2 つのファイルが必要です（どちらも秘密情報・生成物なので
このリポジトリには含めていません。作業ディレクトリに置きます）。

| ファイル | 内容 | 作り方 |
| --- | --- | --- |
| `web-session-<name>.json` | ブラウザのログイン状態（`auth_token` 等） | `x-unofficial-ts` の `node tmp-login-browser.mjs`（実ブラウザでログイン）で取得 |
| `web-operations.json` | Web アプリの GraphQL オペレーション集 | `x-unofficial-ts` の `node dist/cli/web.js import-har x.com.har` で取得（普段のブラウザで x.com を開いて HAR をエクスポート） |

セッションは**アカウントごとに `web-session-<name>.json`** で保存されます
（`x-unofficial-ts` と同じ規約）。

## 使い方

```python
from x_unofficial import XWebClient, Listener, session_for_account

# session_for_account("stderr_log") → ./web-session-stderr_log.json
x = XWebClient(session_for_account("stderr_log"), "web-operations.json")

x.me()
x.user_by_screen_name("elonmusk")
x.user_tweets(user_id, count=20)
x.get_tweet("1234567890")
x.home_timeline() / x.latest_timeline() / x.search("query") / x.bookmarks()
x.notifications(count=20, timeline_type="All")   # "All" | "Priority" | "Mentions"
x.tweet("hello") / x.delete_tweet(id) / x.like(id) / x.follow(screen_name) ...
```

### 344（1日あたりの投稿上限）の自動再ログイン

`relogin` フックに「新しいセッションを返す関数」を渡せば、344 やサイレント拒否時に
自動で再ログインしてリトライします（TS クライアントと同じ挙動）：

```python
x = XWebClient(session, "web-operations.json",
               relogin=lambda: browser_login())   # 自分のログイン処理を渡す
```

## リスナー（イベントを待ち続ける）

Web API にプッシュチャネルがないため、「イベント待ち」は長時間ポーラーです。
`Listener` は設定したタイムラインを `interval` 秒ごとに取得し、差分を
イベントとして handler に渡します。Ctrl+C（または `stop()`）まで走り、
ポーリングエラーは `error` イベントとして出して継続します。

```python
l = Listener(x, sources=("notifications", "home"), interval=30)  # + "latest", "own_tweets"
l.on("notification", lambda e: print(e.data["actors"], e.data["message"]))
l.on("home_item",    lambda e: print(e.data["author"], e.data["text"]))
l.run()   # Ctrl+C までブロック。最初のポーリングは seen-set のシードのみ
```

### イベント

| kind           | source         | `data` の主なフィールド                                                              |
| -------------- | -------------- | ------------------------------------------------------------------------------------ |
| `notification` | notifications  | `type`（アイコン例 `heart_icon`）、`message`、`actors`（スクリーン名）、`tweet`、`timestamp`、`id` |
| `home_item`    | home / latest  | `id`、`text`、`author`、`authorId`、`createdAt`、`likes`、`raw`                       |
| `tweet`        | own_tweets     | `home_item` と同じ                                                                    |
| `error`        | any            | エラーメッセージ（ポーリングは継続）                                                  |
| `start`/`stop` | listener       | ライフサイクル                                                                        |

すべてのイベントに `raw`（GraphQL の生データ）と `ts` が付きます。

## 例（`examples/`）

```bash
# 通知・ホームを待ち続ける
python examples/listen.py [account] [interval]

# ログイン（既存セッションがあれば再利用）→ ツイート投稿
X_ID=stderr_log X_PASSWORD=... X_NAME=stderr_log \
python examples/login_and_tweet.py "hello from python"
```

`login_and_tweet.py` はログインに `x-unofficial-ts` の実ブラウザログイン
（`node tmp-login-browser.mjs`、playwright-core）を subprocess で呼びます。
スクリプトの場所の自動探索順: `X_LOGIN_SCRIPT` 環境変数 → cwd →
このリポジトリのルート → 隣の `x-unofficial-ts` チェックアウト。
`web-session*.json` / `web-operations.json` は cwd を基準にします
（`X_SESSION` / `X_OPERATIONS` で変更可）。

## 内部メモ

- `notifications()` は Web アプリの現行 Relay 永続クエリ
  （`notificationsQuery`、queryId `4YyU2z69DJqNMTdzPyWHjw`）を使います。
  古い `NotificationsTimeline` の queryId はサーバー内で Internal server error。
  Relay は `__relay_internal__pv__*` の provided 変数を要求するので、メソッド内で送っています。
- タイムラインのネストは `viewer_v2.user_results.result.notification_timeline.timeline`
  （通知）、`home.home_timeline_urt`（home/latest）、`user.result.timeline`（ユーザー）の
  3 系統で、`Listener` がすべて展開します。
- ヘッダーは TS クライアントと同様で、リクエストごとに 70 バイトのランダムバイト列の
  base64 を `x-client-transaction-id` として生成します（UUID だとサイレント拒否される）。
- リトライセマンティクスも同一: 226 のバックオフ、344 の再ログインフック、
  サイレント拒否のリトライ、空 404 の GET→POST。

## License

MIT — 詳細は [LICENSE](LICENSE)
