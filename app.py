import asyncio
import hashlib
import hmac
import io
import logging
import os
import re
import secrets
import smtplib
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Annotated, Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from contextlib import asynccontextmanager

import crypto_utils
import requests
import stripe
from docx import Document
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from pypdf import PdfReader

from fastapi.responses import HTMLResponse, RedirectResponse, Response as PlainResponse
from starlette.middleware.base import BaseHTTPMiddleware

from ai_agents import (
    CATEGORY_LABELS,
    LEVEL_LABELS,
    REGION_LABELS,
    REGIONS_BY_CATEGORY,
    ROLE_LABELS,
    answer_finance_economics_question,
)
from lang_utils import ai_agents_email_subject, default_question, normalize_lang
from legal_pages import markdown_to_html
from auth import (
    AuthError,
    create_app_token,
    create_mfa_token,
    decode_app_token,
    decode_mfa_token,
    exchange_github_code_for_user,
    exchange_microsoft_code_for_user,
    verify_apple_identity_token,
    verify_google_id_token,
)
from auth import JWT_SECRET as JWT_SECRET_FOR_PEPPER
from db import (
    count_security_events_from_ip,
    attach_referral,
    count_recent_referrals,
    create_referral_code,
    get_referral_code,
    get_user_referral,
    grant_trial,
    owner_logged_in_from_ip,
    record_referral_click,
    record_referral_payment,
    referral_stats,
    set_referral_code_disabled,
    add_token_usage,
    bump_token_version,
    create_code_login,
    create_session,
    create_task,
    delete_generation,
    delete_history_entry,
    delete_mfa,
    delete_user_account,
    delete_session,
    delete_task,
    enable_mfa,
    get_activity_summary,
    get_admin_overview,
    get_ai_agents_subscription,
    get_code_login_by_email,
    get_generation,
    get_history_entry,
    get_mfa_enrollment,
    get_latest_terms_acceptance,
    get_or_create_entitlement,
    get_token_version,
    get_user_email,
    get_user_id_by_stripe_customer,
    init_db,
    is_mfa_enabled,
    list_due_ai_agents_subscriptions,
    list_due_reminders,
    list_generations,
    list_history_entries,
    list_login_events,
    list_prompt_entries,
    list_security_events,
    list_sessions,
    list_tasks,
    mark_ai_agents_subscription_sent,
    mark_task_reminded,
    get_prompt_analytics,
    get_prompt_entry_detail,
    record_activity_ping,
    record_security_event,
    record_terms_acceptance,
    save_generation,
    save_history_entry,
    set_generation_privacy,
    set_history_entry_privacy,
    set_mfa_secret,
    set_plan,
    user_exists,
    set_stripe_customer,
    set_task_status,
    update_code_login_hash,
    update_history_entry,
    update_session,
    upsert_ai_agents_subscription,
    upsert_user,
)
from mfa import generate_secret as generate_mfa_secret
from mfa import provisioning_uri as mfa_provisioning_uri
from mfa import verify_code as verify_mfa_code
from course_guide import answer_course_question
from exclamation import brush_off_if_exclamation
from mailer import is_configured as is_mail_configured
from mailer import send_email
from outline import generate_outline
from paper_writer import generate_paper_body
from search import search_literature_diverse
from study_notes import generate_study_notes
from task_estimator import estimate_task_duration
from task_generator import build_xlsx_bytes, generate_task_spreadsheet, generate_task_text
from translate import LANGUAGE_NAMES, translate_titles

logger = logging.getLogger(__name__)


def _send_due_task_reminders() -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    for task in list_due_reminders(now_iso):
        if task.get("email"):
            deadline_line = f"締切: {task['deadline']}\n" if task.get("deadline") else ""
            send_email(
                task["email"],
                "【THYNORA】タスクのリマインド",
                f"見積もっていた作業時間の目安になりました:\n\n"
                f"{task['description']}\n\n"
                f"見積もり所要時間: 約{task['estimated_minutes']}分\n"
                f"{deadline_line}\n"
                "アプリを開いて進み具合を確認しましょう。",
            )
        # メール未登録のユーザーは送れないが、無限に再試行し続けないよう既読扱いにする。
        mark_task_reminded(task["id"])


async def _task_reminder_loop() -> None:
    while True:
        try:
            _send_due_task_reminders()
        except Exception:
            logger.exception("タスクリマインダーの送信処理でエラーが発生しました")
        await asyncio.sleep(TASK_REMINDER_POLL_SECONDS)


# ai-agentsで「毎朝9時にリマインド」に登録したユーザーへ、その日の経済・金融レポートを
# メールで届ける。日次のポーリング(_ai_agents_report_loop)で、JSTの9時を過ぎていて
# かつ今日まだ送っていないユーザーだけを対象にする(1日1回に限定するのが目的で、
# 「ちょうど9:00:00」を厳密に狙う必要はない)。
_AI_AGENTS_REPORT_JST = timezone(timedelta(hours=9))


def _send_due_ai_agents_reports() -> None:
    now_jst = datetime.now(_AI_AGENTS_REPORT_JST)
    if now_jst.hour < 9:
        return

    today = now_jst.strftime("%Y-%m-%d")
    for sub in list_due_ai_agents_subscriptions(today):
        user_id = sub["user_id"]
        email = sub.get("email")
        if not email:
            # メール未登録では送りようがないが、無限に再試行し続けないよう既読扱いにする。
            mark_ai_agents_subscription_sent(user_id, today)
            continue

        profile = sub["profile"]
        sub_lang = normalize_lang(profile.get("lang"))
        result = answer_finance_economics_question(
            profile.get("level", ""),
            profile.get("role", ""),
            profile.get("purpose", ""),
            profile.get("categories", []),
            profile.get("regions", {}),
            [{"role": "user", "content": default_question(sub_lang)}],
            sub_lang,
        )
        usage = result.pop("_token_usage", {"input_tokens": 0, "output_tokens": 0})
        add_token_usage(user_id, usage["input_tokens"] + usage["output_tokens"])

        send_email(
            email,
            ai_agents_email_subject(sub_lang),
            result["answer"],
        )
        mark_ai_agents_subscription_sent(user_id, today)


async def _ai_agents_report_loop() -> None:
    while True:
        try:
            _send_due_ai_agents_reports()
        except Exception:
            logger.exception("ai-agentsの定期レポート送信でエラーが発生しました")
        await asyncio.sleep(AI_AGENTS_REPORT_POLL_SECONDS)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    reminder_task = asyncio.create_task(_task_reminder_loop())
    ai_agents_report_task = asyncio.create_task(_ai_agents_report_loop())
    try:
        yield
    finally:
        reminder_task.cancel()
        ai_agents_report_task.cancel()


# フロントエンド(frontend/index.html)が実際に読み込む外部オリジンだけを許可する
# Content-Security-Policy。トークンはlocalStorageに保存しているため、万一XSSが
# 混入しても任意ドメインへの持ち出し(exfiltration)やインラインスクリプト実行を
# CSPで塞ぐのが狙い。新たに外部スクリプト/APIを追加した場合はここも更新すること。
CONTENT_SECURITY_POLICY = "; ".join([
    "default-src 'self'",
    "script-src 'self' https://accounts.google.com",
    # Viteのビルド出力に含まれる<style>タグ(起動演出)のためstyle-srcのみ'unsafe-inline'を許容する。
    # スクリプトの実行はscript-srcで厳格に絞っているため、XSSの主な入口はここでは塞がれたまま。
    # https://accounts.google.com はGoogle Identity Servicesのサインインボタンが読み込む
    # スタイルシート(https://accounts.google.com/gsi/style)用。
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://accounts.google.com",
    "font-src 'self' https://fonts.gstatic.com",
    "img-src 'self' data:",
    "connect-src 'self' https://accounts.google.com",
    "frame-src https://accounts.google.com",
    "frame-ancestors 'self'",
    "base-uri 'none'",
    "form-action 'self'",
])


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """通信の保護: FORCE_HTTPS時はHTTPをHTTPSへリダイレクトしHSTSを付与する。
    あわせて基本的なセキュリティヘッダーを全レスポンスに付ける。"""

    async def dispatch(self, request: Request, call_next):
        if FORCE_HTTPS:
            scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
            host = request.url.hostname or ""
            if scheme == "http" and host not in ("localhost", "127.0.0.1"):
                return RedirectResponse(str(request.url.replace(scheme="https")), status_code=308)

        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        # Viteのビルド出力(/assets/*)はファイル名にコンテンツハッシュが入るため、
        # 中身が変わればURLも変わる → 恒久キャッシュして問題ない。
        # 一方それ以外(index.html本体やSPAフォールバック)はどのハッシュ付きJSを読むかを
        # 指定する張本人なので、ブラウザのヒューリスティックキャッシュで長時間居座られると
        # デプロイ後も古いバンドルを読み続けてしまう。毎回サーバーに再検証させる。
        if request.url.path.startswith("/assets/"):
            response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
        elif request.method == "GET" and "text/html" in response.headers.get("content-type", ""):
            response.headers["Cache-Control"] = "no-cache"
        if FORCE_HTTPS:
            # preload: HSTS事前読み込みリスト(hstspreload.org)への登録を見据えて付与する。
            # ヘッダーを送るだけでは自動登録されない(登録には別途申請が必要)ため、
            # 現時点では「登録した場合に備えて矛盾のない設定にしておく」意味合い。
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains; preload"
            )
        return response


app = FastAPI(lifespan=_lifespan)
app.add_middleware(SecurityHeadersMiddleware)
init_db()

# 内容を抜粋してプロンプトに含める対応ファイル形式。それ以外はファイル名のみ考慮する。
TEXT_FILE_EXTENSIONS = {".txt", ".md", ".markdown", ".csv"}
PDF_EXTENSIONS = {".pdf"}
DOCX_EXTENSIONS = {".docx"}
MAX_EXCERPT_CHARS = 4000

# /study-notes は分析対象そのものが資料本文なので、参考資料としての抜粋(MAX_EXCERPT_CHARS)より
# 大きく取る。
STUDY_NOTES_MAX_CHARS = 20000

# アップロードファイル1件あたりの上限サイズ。無制限だとメモリ枯渇や
# Claude APIへの巨大プロンプト送信(コスト暴走)につながるため、抜粋に使う分量
# よりかなり大きめだが有限の上限を設ける。
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_MB", "20")) * 1024 * 1024

# 以下、Claude APIに渡すリクエストの分量に上限を設ける定数。無制限だと
# 1リクエストでの巨大プロンプト送信(コスト暴走・メモリ圧迫)を許してしまう。
MAX_DESCRIPTION_LENGTH = 4000
MAX_COURSE_CHAT_MESSAGES = 60
MAX_AI_AGENTS_CHAT_MESSAGES = 60
MAX_PAPER_BODY_SECTIONS = 30
MAX_TRANSLATE_TITLES = 50
MAX_TOPIC_LENGTH = 2000
MAX_STUDY_NOTES_FOCUS_LENGTH = 500

# /history, /mode-history の limit クエリパラメータの上限。上限が無いと
# limit=999999999 のような指定でDBから大量に読み出させたり、負の値を渡してSQLiteの
# LIMIT無効化(LIMIT -1は無制限)を悪用させたりできてしまう。
HISTORY_PAGE_SIZE_MAX = 200

# _attach_literature の並列検索スレッド数の上限(セクション数にそのまま比例させない)。
MAX_LITERATURE_SEARCH_WORKERS = 8

# 初回プロンプト送信時に確認する分量(文字数)の選択肢。
LENGTH_OPTION_RANGES = [
    ("1-100", 1, 100),
    ("101-1000", 101, 1000),
    ("1001-3000", 1001, 3000),
    ("3001-5000", 3001, 5000),
    ("5001-10000", 5001, 10000),
]
LENGTH_OPTION_KEYS = {key for key, _, _ in LENGTH_OPTION_RANGES}

_LENGTH_UNIT = {"ja": "文字", "en": "characters", "ko": "자"}
_LENGTH_QUESTION_MESSAGE = {
    "ja": "生成する分量の目安を選んでください。",
    "en": "Please choose the target length.",
    "ko": "생성할 분량의 기준을 선택해 주세요.",
}


def _length_options(lang: str) -> list:
    unit = _LENGTH_UNIT.get(lang, _LENGTH_UNIT["ja"])
    sep = "-" if lang == "en" else "〜"
    return [{"key": key, "label": f"{lo}{sep}{hi}{unit}"} for key, lo, hi in LENGTH_OPTION_RANGES]

# 開発時のみ: この値を設定すると、Apple/Google/GitHubでのログインを経ずに
# `X-Dev-User-Id` ヘッダーで任意のuser_idを名乗ってアクセスできる。
# 本番環境では絶対に設定しないこと(誰でも他人になりすませてしまう)。
DEV_BYPASS_USER_ID = os.getenv("DEV_BYPASS_USER_ID", "").strip()

# 運営者向け管理ダッシュボード(/admin/overview)へのアクセスを許可するアカウント。
# カンマ区切りで複数指定可能。どちらも未設定なら誰も/admin/overviewにアクセスできない。
# ADMIN_EMAILS: users.emailと突き合わせる(Apple/Google/GitHub/メールログインの全方式で使える)。
# ADMIN_USER_IDS: user_idと直接突き合わせる(DEV_BYPASS_USER_IDでのローカル確認用)。
ADMIN_EMAILS = {e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()}
ADMIN_USER_IDS = {u.strip() for u in os.getenv("ADMIN_USER_IDS", "").split(",") if u.strip()}

# /generate 1件あたりClaude APIを呼ぶため、誤操作や不具合でのコスト暴走を防ぐための
# 簡易レート制限(ユーザーごとの1分あたりの上限リクエスト数)。0以下で無効化。
GENERATE_RATE_LIMIT_PER_MINUTE = int(os.getenv("GENERATE_RATE_LIMIT_PER_MINUTE", "20"))

# メール+ログインコード方式のサインアップ/再発行の乱用(他人のメールへの
# スパム送信等)を防ぐための、メールアドレスごとの1分あたりの上限リクエスト数。
CODE_AUTH_RATE_LIMIT_PER_MINUTE = int(os.getenv("CODE_AUTH_RATE_LIMIT_PER_MINUTE", "5"))

# 上記はメールアドレスごとの上限だが、それとは別に発信元IPごとの上限も設ける。
# メールアドレス単位の制限だけだと、1つのIPから多数の「他人のメールアドレス」に
# 次々とログインコードを送りつける迷惑メール踏み台にできてしまうため。
# 1つのオフィス/NAT配下から複数ユーザーが使うケースを考慮し、メール単位より緩めにする。
CODE_AUTH_IP_RATE_LIMIT_PER_MINUTE = int(os.getenv("CODE_AUTH_IP_RATE_LIMIT_PER_MINUTE", "20"))
# 招待コード: リンクのクリック記録とコード確認を、1つのIPから1分あたり何回まで受け付けるか
REFERRAL_IP_RATE_LIMIT_PER_MINUTE = int(os.getenv("REFERRAL_IP_RATE_LIMIT_PER_MINUTE", "30"))

# ログインコード/MFAコードの連続失敗によるアカウント一時ロック。
# 直近LOCKOUT_SECONDSの間にMAX_FAILURES回失敗すると、最後の失敗からLOCKOUT_SECONDSの間は
# そのメールアドレスでのログインを拒否する。MAX_FAILURESが0以下なら無効。
CODE_AUTH_MAX_FAILURES = int(os.getenv("CODE_AUTH_MAX_FAILURES", "10"))
CODE_AUTH_LOCKOUT_SECONDS = int(os.getenv("CODE_AUTH_LOCKOUT_SECONDS", "900"))

# ログインコードの有効期限(既定24時間)。単なる乱数の「恒久パスワード」化を防ぐため、
# 発行(または再発行)から一定時間が過ぎたコードは(正しくても)ログインに使えなくする。
# 0以下で無効化(無期限)。
CODE_LOGIN_TTL_SECONDS = int(os.getenv("CODE_LOGIN_TTL_SECONDS", str(24 * 60 * 60)))
# App Storeの審査担当者用のアカウント(メールアドレス1つ)だけは、コードの有効期限を適用しない。
# 審査は数日かかることがあり、途中でコードが切れると担当者がログインできず審査が止まるため。
# 失敗回数によるロックとレート制限は、通常のアカウントと同じく適用する。審査が終わったら未設定に戻す。
APP_REVIEW_EMAIL = os.getenv("APP_REVIEW_EMAIL", "").strip().lower()

# 本番で1にすると、HTTPアクセスをHTTPSへリダイレクトしHSTSヘッダーを付与する。
FORCE_HTTPS = os.getenv("FORCE_HTTPS", "").strip() in ("1", "true", "yes")
# Renderは全サービスにRENDER=trueを自動設定する。ローカル開発(SMTP未設定でログ出力に
# フォールバックする)と本番(メール送信必須・DEV_BYPASS強制無効化・DATA_ENCRYPTION_KEY
# 必須等)を区別するために使う。Renderを介さない自前ホスティングでも同じ本番向けの
# 厳格化を有効にできるよう、APP_ENV=production でも明示的にオプトインできるようにする。
IS_PRODUCTION = bool(os.getenv("RENDER")) or os.getenv("APP_ENV", "").strip().lower() == "production"

# 保存データの暗号化(AES-256-GCM、crypto_utils参照)は本番では必須にする。
# DATA_ENCRYPTION_KEY未設定のまま気づかず本番稼働し、生成内容やMFAシークレットが
# 平文でSQLiteに保存され続ける事態を防ぐための起動時フェイルファスト。
if IS_PRODUCTION and not crypto_utils.is_configured():
    raise RuntimeError(
        "本番環境ではDATA_ENCRYPTION_KEY(保存データのAES-256-GCM暗号化鍵)の設定が必須です。"
        "python -c \"from crypto_utils import generate_key; print(generate_key())\" で生成し、"
        "Renderの環境変数に設定してください。"
    )

# /course-chat 1件あたりClaude APIを呼ぶため、/generateと同様にユーザーごとの
# 1分あたりの上限リクエスト数でコスト暴走を防ぐ。0以下で無効化。
COURSE_CHAT_RATE_LIMIT_PER_MINUTE = int(os.getenv("COURSE_CHAT_RATE_LIMIT_PER_MINUTE", "20"))

# /ai-agents-chat 1件あたりClaude APIを呼ぶため、/course-chatと同様にユーザーごとの
# 1分あたりの上限リクエスト数でコスト暴走を防ぐ。0以下で無効化。
AI_AGENTS_CHAT_RATE_LIMIT_PER_MINUTE = int(os.getenv("AI_AGENTS_CHAT_RATE_LIMIT_PER_MINUTE", "20"))

# /tasks 1件あたりClaude APIを呼ぶため、同様にユーザーごとの1分あたりの上限リクエスト数で
# コスト暴走を防ぐ。0以下で無効化。
TASK_RATE_LIMIT_PER_MINUTE = int(os.getenv("TASK_RATE_LIMIT_PER_MINUTE", "20"))

# /task-generator 1件あたりClaude APIを呼ぶため(Excelの場合はさらにファイル組み立ても
# 発生する)、同様にユーザーごとの1分あたりの上限リクエスト数でコスト暴走を防ぐ。0以下で無効化。
TASK_GENERATOR_RATE_LIMIT_PER_MINUTE = int(os.getenv("TASK_GENERATOR_RATE_LIMIT_PER_MINUTE", "20"))

# /study-notes 1件あたりClaude APIを呼ぶため、同様にユーザーごとの1分あたりの上限リクエスト数で
# コスト暴走を防ぐ。0以下で無効化。
STUDY_NOTES_RATE_LIMIT_PER_MINUTE = int(os.getenv("STUDY_NOTES_RATE_LIMIT_PER_MINUTE", "20"))

# /literature/translate 1件あたりClaude APIを呼ぶため、同様にユーザーごとの
# 1分あたりの上限リクエスト数でコスト暴走を防ぐ。0以下で無効化。
TRANSLATE_RATE_LIMIT_PER_MINUTE = int(os.getenv("TRANSLATE_RATE_LIMIT_PER_MINUTE", "20"))

# /activity/ping はClaude APIを呼ばないが、フロントは60秒に1回叩くだけなので、
# 想定外の連打だけを弾ける程度の緩い上限にしておく。0以下で無効化。
ACTIVITY_PING_RATE_LIMIT_PER_MINUTE = int(os.getenv("ACTIVITY_PING_RATE_LIMIT_PER_MINUTE", "6"))

# タスクのリマインド時刻を何秒おきにチェックしてメール送信するか。
TASK_REMINDER_POLL_SECONDS = int(os.getenv("TASK_REMINDER_POLL_SECONDS", "60"))

# ai-agentsの「毎朝9時にリマインド」を何秒おきにチェックして送信するか。
# 秒単位で9時ちょうどを狙う必要はない(1日1回に限定するのが目的)ため、taskのリマインドより緩め。
AI_AGENTS_REPORT_POLL_SECONDS = int(os.getenv("AI_AGENTS_REPORT_POLL_SECONDS", "300"))

# 月額プランごとのトークン枠(仮の数値)。従来値の25%(75%減)で運用。
PLAN_TOKEN_QUOTAS: Dict[str, int] = {
    "free": 50_000,
    "pro": 300_000,
    "max": 1_500_000,
    # 登録せずに試す「ゲスト」(App Storeの審査要件: アカウントなしでも機能を試せること)。少なめにする
    "guest": int(os.getenv("GUEST_TOKEN_QUOTA", "10000")),
}
# 1つのIPから1日に作れるゲストの数(使える量の上限を、ゲストを作り直して回避されないように)
GUEST_SIGNUPS_PER_IP_PER_DAY = int(os.getenv("GUEST_SIGNUPS_PER_IP_PER_DAY", "5"))

# --- Stripe(サブスク課金) ---
# 空のままなら/billing/*は503を返すだけで、それ以外の機能には一切影響しない。
stripe.api_key = os.getenv("STRIPE_SECRET_KEY", "").strip()
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "").strip()
# チェックアウト完了後にユーザーを戻す先(本番ではデプロイ先のフロントエンドURLを設定する)。
FRONTEND_ORIGIN = os.getenv("FRONTEND_ORIGIN", "http://localhost:5173").rstrip("/")

# Stripeで作成した月額プランのPrice ID。プラン名→Price ID、Price ID→プラン名の両方向で使う。
STRIPE_PLAN_PRICE_IDS: Dict[str, str] = {
    "pro": os.getenv("STRIPE_PRICE_ID_PRO", "").strip(),
    "max": os.getenv("STRIPE_PRICE_ID_MAX", "").strip(),
}
STRIPE_PRICE_ID_TO_PLAN: Dict[str, str] = {
    price_id: plan for plan, price_id in STRIPE_PLAN_PRICE_IDS.items() if price_id
}

_rate_limit_lock = Lock()
_rate_limit_state: Dict[str, Tuple[int, int]] = {}

# メールアドレス → (最後に失敗した時刻, 直近ウィンドウ内の連続失敗回数)
_login_failure_state: Dict[str, Tuple[float, int]] = {}

# 上記2つの辞書は、異なるメールアドレス/キーを大量に叩かれ続けると際限なく肥大化する
# (プロセスが再起動されるまでエントリが残り続ける)。呼び出し一定回数ごとに、既に
# 無意味になった古いエントリをまとめて掃除してメモリ使用量に上限をかける。
_STATE_PRUNE_EVERY_N_CALLS = 500
_prune_call_counter = 0


def _prune_expired_rate_limit_state(now_window: int) -> None:
    """現在のウィンドウに属さないrate-limitエントリを削除する(呼び出し元でロック済み前提)。

    ウィンドウが変われば、そのキーの古いカウントは_enforce_rate_limit側でもリセットされる
    ので、削除しても正しさには影響しない(次回そのキーが来た時点で0から数え直すだけ)。
    """
    stale_keys = [k for k, (window_start, _) in _rate_limit_state.items() if window_start != now_window]
    for k in stale_keys:
        del _rate_limit_state[k]


def _prune_expired_login_failure_state(now: float) -> None:
    """ロック期間が完全に過ぎたlogin-failureエントリを削除する(呼び出し元でロック済み前提)。"""
    stale_keys = [
        k for k, (last_failure, _) in _login_failure_state.items()
        if now - last_failure >= CODE_AUTH_LOCKOUT_SECONDS
    ]
    for k in stale_keys:
        del _login_failure_state[k]


def _maybe_prune_state_locked(now: float, now_window: int) -> None:
    """呼び出し一定回数ごとに古いエントリを掃除する。呼び出し元でロック済み前提。"""
    global _prune_call_counter
    _prune_call_counter += 1
    if _prune_call_counter % _STATE_PRUNE_EVERY_N_CALLS == 0:
        _prune_expired_rate_limit_state(now_window)
        _prune_expired_login_failure_state(now)


LOCKED_MESSAGE = "ログインの失敗が続いたため、このアカウントは一時的にロックされています。しばらく待ってから再試行してください。"


def _enforce_not_locked(key: str) -> None:
    if CODE_AUTH_MAX_FAILURES <= 0:
        return
    with _rate_limit_lock:
        state = _login_failure_state.get(key)
        if state is None:
            return
        last_failure, count = state
        if time.time() - last_failure >= CODE_AUTH_LOCKOUT_SECONDS:
            del _login_failure_state[key]
            return
        locked = count >= CODE_AUTH_MAX_FAILURES
    if locked:
        raise HTTPException(status_code=423, detail=LOCKED_MESSAGE)


def _register_login_failure(key: str) -> None:
    """失敗を記録し、上限に達した時点でロックをセキュリティイベントとして残す。"""
    if CODE_AUTH_MAX_FAILURES <= 0:
        return
    now = time.time()
    with _rate_limit_lock:
        last_failure, count = _login_failure_state.get(key, (now, 0))
        if now - last_failure >= CODE_AUTH_LOCKOUT_SECONDS:
            count = 0
        count += 1
        _login_failure_state[key] = (now, count)
        _maybe_prune_state_locked(now, int(now // 60))
    if count == CODE_AUTH_MAX_FAILURES:
        record_security_event("login_locked", key, f"{count}回連続で失敗したため{CODE_AUTH_LOCKOUT_SECONDS}秒間ロック")


def _clear_login_failures(key: str) -> None:
    with _rate_limit_lock:
        _login_failure_state.pop(key, None)


# 開発用ログイン(X-Dev-User-Id ヘッダー / POST /auth/dev)は、このMacで直接動かして
# いるときにだけ使うことを想定している。IS_PRODUCTIONでなくても、バックエンドは既定で
# 0.0.0.0で待ち受けており同じLAN上の別端末から直接アクセスできてしまうため、環境に
# 加えて「TCP接続の実際の送信元がこのマシン自身(ループバック)かどうか」でも絞り込む。
# X-Forwarded-Forは接続元が自由に詐称できるヘッダーなので信用せず、Starlette/uvicornが
# 実際のソケットから取るrequest.client.hostだけを見る。
# "testclient" はStarletteのTestClient(ネットワークを経由しないin-process呼び出し)が
# 使うプレースホルダーホスト名で、テストスイートがこの経路を使い続けられるように許可する。
_DEV_BYPASS_ALLOWED_HOSTS = {"127.0.0.1", "::1", "testclient"}
CURRENT_TERMS_VERSION = "2026-11-15"


def _is_same_machine_request(request: Request) -> bool:
    client_host = request.client.host if request.client else None
    return client_host in _DEV_BYPASS_ALLOWED_HOSTS


def get_current_user(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_dev_user_id: Optional[str] = Header(default=None),
) -> str:
    """Bearerトークン(アプリ独自のセッションJWT)を検証し、user_idを返す。

    DEV_BYPASS_USER_ID が設定されている開発環境に限り、X-Dev-User-Id ヘッダーで
    Sign in with Appleを経ずにuser_idを直接指定できる(ローカルでの動作確認用)。
    ただしこのMac自身からのアクセス(ループバック)でなければ使えない。

    IS_PRODUCTION(Render上での実行)の場合は、DEV_BYPASS_USER_IDが誤って
    設定されていてもこのバイパスを無効化する(任意のuser_idへのなりすましを
    許してしまうため、環境変数の設定ミス1つで本番が突破される事態を防ぐ)。
    """
    if DEV_BYPASS_USER_ID and x_dev_user_id and not IS_PRODUCTION and _is_same_machine_request(request):
        user_id = x_dev_user_id
    else:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="missing bearer token")

        token = authorization[len("Bearer "):].strip()
        try:
            user_id, token_version = decode_app_token(token)
        except AuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

        # ログアウト(全端末)・MFA有効化/無効化でtoken_versionが繰り上がっていたら、
        # 有効期限内のJWTでも「既に失効したセッション」として拒否する。
        if token_version != get_token_version(user_id):
            raise HTTPException(status_code=401, detail="session has been signed out, please log in again")

    terms_endpoint = request.url.path == "/me/terms-acceptance" and request.method == "POST"
    if IS_PRODUCTION and request.url.path != "/me" and not terms_endpoint:
        acceptance = get_latest_terms_acceptance(user_id)
        if not acceptance or acceptance["terms_version"] != CURRENT_TERMS_VERSION:
            raise HTTPException(status_code=428, detail="Current terms of service must be accepted")
    return user_id


def _is_admin(user_id: str) -> bool:
    if not ADMIN_EMAILS and not ADMIN_USER_IDS:
        return False
    if user_id in ADMIN_USER_IDS:
        return True
    email = get_user_email(user_id)
    return bool(email and email.strip().lower() in ADMIN_EMAILS)


def require_admin(user_id: str = Depends(get_current_user)) -> str:
    if not _is_admin(user_id):
        raise HTTPException(status_code=403, detail="管理者権限が必要です")
    return user_id


def _enforce_rate_limit(bucket: str, key: str, limit: int, message: str) -> None:
    if limit <= 0:
        return

    state_key = f"{bucket}:{key}"
    now = time.time()
    window = int(now // 60)
    with _rate_limit_lock:
        window_start, count = _rate_limit_state.get(state_key, (window, 0))
        if window_start != window:
            window_start, count = window, 0
        count += 1
        _rate_limit_state[state_key] = (window_start, count)
        _maybe_prune_state_locked(now, window)

    if count > limit:
        raise HTTPException(status_code=429, detail=message)


def _enforce_generate_rate_limit(key: str) -> None:
    _enforce_rate_limit(
        "generate",
        key,
        GENERATE_RATE_LIMIT_PER_MINUTE,
        "generateのレート制限を超えました。しばらく待って再試行してください。",
    )


def _enforce_code_auth_rate_limit(email: str) -> None:
    _enforce_rate_limit(
        "code-auth",
        email,
        CODE_AUTH_RATE_LIMIT_PER_MINUTE,
        "リクエストが多すぎます。しばらく待って再試行してください。",
    )


def _enforce_code_auth_ip_rate_limit(ip_address: str) -> None:
    """1つのIPから多数の他人のメールアドレスへ送りつける迷惑メール踏み台を防ぐ。"""
    if not ip_address:
        return
    _enforce_rate_limit(
        "code-auth-ip",
        ip_address,
        CODE_AUTH_IP_RATE_LIMIT_PER_MINUTE,
        "リクエストが多すぎます。しばらく待って再試行してください。",
    )


def _enforce_course_chat_rate_limit(key: str) -> None:
    _enforce_rate_limit(
        "course-chat",
        key,
        COURSE_CHAT_RATE_LIMIT_PER_MINUTE,
        "course-chatのレート制限を超えました。しばらく待って再試行してください。",
    )


def _enforce_ai_agents_chat_rate_limit(key: str) -> None:
    _enforce_rate_limit(
        "ai-agents-chat",
        key,
        AI_AGENTS_CHAT_RATE_LIMIT_PER_MINUTE,
        "ai-agents-chatのレート制限を超えました。しばらく待って再試行してください。",
    )


def _enforce_translate_rate_limit(key: str) -> None:
    _enforce_rate_limit(
        "literature-translate",
        key,
        TRANSLATE_RATE_LIMIT_PER_MINUTE,
        "翻訳のレート制限を超えました。しばらく待って再試行してください。",
    )


def _enforce_activity_ping_rate_limit(key: str) -> None:
    _enforce_rate_limit(
        "activity-ping",
        key,
        ACTIVITY_PING_RATE_LIMIT_PER_MINUTE,
        "activity pingのレート制限を超えました。",
    )


def _enforce_task_rate_limit(key: str) -> None:
    _enforce_rate_limit(
        "tasks",
        key,
        TASK_RATE_LIMIT_PER_MINUTE,
        "タスク作成のレート制限を超えました。しばらく待って再試行してください。",
    )


def _enforce_task_generator_rate_limit(key: str) -> None:
    _enforce_rate_limit(
        "task-generator",
        key,
        TASK_GENERATOR_RATE_LIMIT_PER_MINUTE,
        "task-generatorのレート制限を超えました。しばらく待って再試行してください。",
    )


def _enforce_study_notes_rate_limit(key: str) -> None:
    _enforce_rate_limit(
        "study-notes",
        key,
        STUDY_NOTES_RATE_LIMIT_PER_MINUTE,
        "study-notesのレート制限を超えました。しばらく待って再試行してください。",
    )


class AppleSignInRequest(BaseModel):
    identity_token: str


class GoogleSignInRequest(BaseModel):
    id_token: str


class GitHubSignInRequest(BaseModel):
    code: str


class MicrosoftSignInRequest(BaseModel):
    code: str
    redirect_uri: str


# 以下、Fieldのmax_lengthは「壊れた入力を拒否する」ためではなく、無制限の巨大な
# リクエストボディでメモリ・Claude APIコストを消費させる攻撃(DoS/コスト暴走)を
# 防ぐための上限。実際の利用で必要な長さより十分大きく取ってある。

class CodeSignupRequest(BaseModel):
    email: str = Field(max_length=254)  # RFC 5321の最大長
    # 招待コード(任意)。端末IDと利用環境は、招待コードの不正検知と、iPhoneアプリでの特典の扱いに使う
    referral_code: Optional[str] = Field(default=None, max_length=64)
    device_id: Optional[str] = Field(default=None, max_length=64)
    platform: Optional[str] = Field(default=None, max_length=16)


class CodeLoginRequest(BaseModel):
    email: str = Field(max_length=254)
    code: str = Field(max_length=64)


class CodeReissueRequest(BaseModel):
    email: str = Field(max_length=254)


class MfaCodeRequest(BaseModel):
    code: str = Field(max_length=32)


class MfaVerifyRequest(BaseModel):
    mfa_token: str = Field(max_length=4000)
    code: str = Field(max_length=32)


class PrivacyUpdate(BaseModel):
    is_private: bool


class CheckoutRequest(BaseModel):
    plan: str


class SessionCreate(BaseModel):
    title: str = "新規タブ"


class SessionUpdate(BaseModel):
    title: str
    messages: List[Any] = []


class CourseChatMessage(BaseModel):
    role: str = Field(max_length=20)
    content: str = Field(max_length=8000)


class CourseChatRequest(BaseModel):
    university: str = Field(max_length=200)
    faculty: str = Field(max_length=200)
    department: str = Field(default="", max_length=200)
    messages: List[CourseChatMessage] = Field(max_length=MAX_COURSE_CHAT_MESSAGES)
    history_id: Optional[int] = None
    lang: str = Field(default="ja", max_length=5)


class AiAgentsChatMessage(BaseModel):
    role: str = Field(max_length=20)
    content: str = Field(max_length=8000)


class AiAgentsChatRequest(BaseModel):
    level: str = Field(max_length=30)
    role: str = Field(max_length=30)
    purpose: str = Field(default="", max_length=200)
    categories: List[str] = Field(min_length=1, max_length=2)
    regions: Dict[str, str] = Field(max_length=2)
    messages: List[AiAgentsChatMessage] = Field(max_length=MAX_AI_AGENTS_CHAT_MESSAGES)
    history_id: Optional[int] = None
    lang: str = Field(default="ja", max_length=5)


class AiAgentsSubscriptionRequest(BaseModel):
    enabled: bool
    level: str = Field(max_length=30)
    role: str = Field(max_length=30)
    purpose: str = Field(default="", max_length=200)
    categories: List[str] = Field(min_length=1, max_length=2)
    regions: Dict[str, str] = Field(max_length=2)
    lang: str = Field(default="ja", max_length=5)


class PaperBodyRequest(BaseModel):
    title: str = Field(max_length=300)
    research_question: str = Field(default="", max_length=2000)
    sections: List[Dict[str, Any]] = Field(max_length=MAX_PAPER_BODY_SECTIONS)
    target_length: str = ""
    lang: str = Field(default="ja", max_length=5)


class TranslateTitlesRequest(BaseModel):
    titles: List[Annotated[str, Field(max_length=1000)]] = Field(max_length=MAX_TRANSLATE_TITLES)
    target_lang: str


class TaskCreateRequest(BaseModel):
    description: str = Field(max_length=MAX_DESCRIPTION_LENGTH)
    deadline: Optional[str] = None  # ISO8601文字列(任意)
    lang: str = Field(default="ja", max_length=5)


class TaskStatusUpdate(BaseModel):
    status: str  # "pending" | "done"


class TaskGeneratorRequest(BaseModel):
    description: str = Field(max_length=MAX_DESCRIPTION_LENGTH)
    kind: str = "text"  # "text" | "excel"
    lang: str = Field(default="ja", max_length=5)


def _extract_pdf_text(raw: bytes) -> str:
    reader = PdfReader(io.BytesIO(raw))
    pages = [page.extract_text() or "" for page in reader.pages]
    return "\n".join(pages).strip()


def _extract_docx_text(raw: bytes) -> str:
    document = Document(io.BytesIO(raw))
    paragraphs = [p.text for p in document.paragraphs]
    return "\n".join(paragraphs).strip()


async def _read_upload_within_limit(upload: UploadFile) -> bytes:
    """アップロードファイルをMAX_UPLOAD_BYTESまでのサイズ上限付きで読み込む。

    UploadFile.read()に上限がないため、無制限だとメモリ枯渇やClaude APIへの
    巨大プロンプト送信(コスト暴走)につながる。チャンク単位で読み、上限を
    超えた時点で即座に413を返す(全部読み切ってからチェックすると、その
    「全部読む」こと自体がメモリを圧迫してしまうため)。
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"ファイルサイズが上限({MAX_UPLOAD_BYTES // (1024 * 1024)}MB)を超えています",
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def _describe_upload(upload: UploadFile) -> str:
    """アップロードされたファイルを Claude のプロンプトに含める形式のテキストにする。

    テキスト系ファイル・PDF・Word(.docx)は内容を抜粋し、それ以外
    (画像、旧形式の.docなど)はパース処理を持たないためファイル名のみを伝える。
    """
    filename = upload.filename or "(無題ファイル)"
    ext = os.path.splitext(filename)[1].lower()
    raw = await _read_upload_within_limit(upload)

    if ext in TEXT_FILE_EXTENSIONS:
        try:
            text = raw.decode("utf-8").strip()
        except UnicodeDecodeError:
            return f"- {filename} (テキストとして読み込めませんでした)"
        return f"- {filename}:\n{text[:MAX_EXCERPT_CHARS]}"

    if ext in PDF_EXTENSIONS:
        try:
            text = _extract_pdf_text(raw)
        except Exception:
            return f"- {filename} (PDFの読み取りに失敗しました。ファイル名のみ考慮してください)"
        if not text:
            return f"- {filename} (PDFからテキストを抽出できませんでした。画像のみのPDFの可能性があります)"
        return f"- {filename}:\n{text[:MAX_EXCERPT_CHARS]}"

    if ext in DOCX_EXTENSIONS:
        try:
            text = _extract_docx_text(raw)
        except Exception:
            return f"- {filename} (Wordファイルの読み取りに失敗しました。ファイル名のみ考慮してください)"
        if not text:
            return f"- {filename} (Wordファイルからテキストを抽出できませんでした)"
        return f"- {filename}:\n{text[:MAX_EXCERPT_CHARS]}"

    return f"- {filename} (このファイル形式は内容を解析していません。ファイル名のみ考慮してください)"


async def _extract_study_notes_file_text(upload: UploadFile) -> str:
    """/study-notes向けに、アップロードされたファイルから分析対象の本文全体を抜き出す。

    _describe_uploadと違い、こちらはファイル内容そのものが分析対象なので、
    非対応形式やテキスト抽出に失敗した場合は(黙って無視せず)エラーを返す。
    """
    filename = upload.filename or "(無題ファイル)"
    ext = os.path.splitext(filename)[1].lower()
    raw = await _read_upload_within_limit(upload)

    if ext in TEXT_FILE_EXTENSIONS:
        try:
            return raw.decode("utf-8").strip()
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail=f"{filename} をテキストとして読み込めませんでした")

    if ext in PDF_EXTENSIONS:
        try:
            text = _extract_pdf_text(raw)
        except Exception:
            raise HTTPException(status_code=400, detail=f"{filename} の読み取りに失敗しました")
        if not text:
            raise HTTPException(
                status_code=400,
                detail=f"{filename} からテキストを抽出できませんでした(画像のみのPDFの可能性があります)",
            )
        return text

    if ext in DOCX_EXTENSIONS:
        try:
            text = _extract_docx_text(raw)
        except Exception:
            raise HTTPException(status_code=400, detail=f"{filename} の読み取りに失敗しました")
        if not text:
            raise HTTPException(status_code=400, detail=f"{filename} からテキストを抽出できませんでした")
        return text

    raise HTTPException(
        status_code=400,
        detail=f"{filename} はサポートされていないファイル形式です(.txt/.md/.csv/.pdf/.docxのみ対応)",
    )


def _attach_literature(outline: dict, limit: int = 3) -> dict:
    """各セクションの search_query / search_query_native で OpenAlex を検索し、結果を付加する。

    国際的な(主に英語圏の)文献とテーマの言語圏で発行された文献の両方を混ぜることで、
    引用が特定の国・言語に偏りすぎないようにする(search_literature_diverse参照)。
    セクションごとに別リクエストになるため ThreadPoolExecutor で並列化する。
    一部のセクションで検索が失敗しても、そのセクションの literature を
    空リストにするだけで残りのレスポンスは返す。
    """
    sections = outline.get("sections", [])
    if not sections:
        return outline

    # max_workersをセクション数にそのまま比例させると、Claudeの出力(こちらが直接
    # 制御できない)次第でスレッド数が際限なく増えうる。OpenAlexへの同時リクエスト数を
    # 抑える意味でも、常識的な上限でクランプする。
    max_workers = min(len(sections), MAX_LITERATURE_SEARCH_WORKERS)
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(
                search_literature_diverse,
                section["search_query"],
                section.get("search_query_native", ""),
                limit,
            ): section
            for section in sections
        }
        for future, section in futures.items():
            try:
                section["literature"] = future.result()
            except Exception as exc:
                logger.warning("Literature search failed for a section: %s", type(exc).__name__)
                section["literature"] = []

    return outline


@app.get("/health")
def health():
    return {"status": "ok", "mail_configured": is_mail_configured()}


def _client_ip(request: Request) -> str:
    """プロキシ(Render等)経由のリクエストでも発信元IPを取れるよう、X-Forwarded-Forを見る。

    このヘッダーはクライアントが任意の値を付けて送ってこられるため、先頭(左端)の値は
    クライアント自身が偽装できてしまう。信頼できるのは、自分の直前にいる唯一の
    リバースプロキシ(Render等)が追記した末尾(右端)の値だけなので、そちらを使う
    (Renderは複数ホップを経由しないため、末尾1つだけを信頼すればよい)。
    自前ホスティングで多段プロキシを使う場合は、末尾から数えて何番目を信頼するかを
    別途調整すること。
    """
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return request.client.host if request.client else ""


def _client_user_agent(request: Request) -> str:
    return request.headers.get("user-agent", "")[:300]


PROVIDER_LABELS = {"apple": "Apple", "google": "Google", "github": "GitHub", "microsoft": "Microsoft"}


def _issue_session_token(provider: str, claims: dict, request: Request) -> dict:
    """検証済みclaimsから内部user_id(provider:sub)を組み立て、セッショントークンを発行する。

    プロバイダーが違えば同じ人でも別アカウント扱いになる(自動アカウント統合はしない)。

    このアカウントでMFA(認証アプリ)が有効な場合は、Apple/Google/GitHubでの
    認証だけでは即座にセッションを発行せず、/auth/code/loginと同様に短命の
    仮認証トークンを返す(/auth/mfa/verifyで6桁コードを確認してから本発行する)。
    これが無いと、ログインコード方式にだけMFAが効いてOAuth方式では素通りできて
    しまい、MFAを有効化した意味がなくなる。
    """
    user_id = f"{provider}:{claims['sub']}"
    upsert_user(user_id, claims.get("email"))

    if is_mfa_enabled(user_id):
        return {"mfa_required": True, "mfa_token": create_mfa_token(user_id)}

    record_security_event(
        "login_success",
        user_id,
        PROVIDER_LABELS.get(provider, provider),
        ip_address=_client_ip(request),
        user_agent=_client_user_agent(request),
    )
    return {"token": create_app_token(user_id, get_token_version(user_id))}


@app.post("/auth/apple")
def auth_apple(payload: AppleSignInRequest, request: Request):
    try:
        claims = verify_apple_identity_token(payload.identity_token)
        return _issue_session_token("apple", claims, request)
    except AuthError as exc:
        record_security_event(
            "login_failed", "apple", str(exc), ip_address=_client_ip(request), user_agent=_client_user_agent(request)
        )
        raise HTTPException(status_code=401, detail=str(exc)) from exc


@app.post("/auth/google")
def auth_google(payload: GoogleSignInRequest, request: Request):
    try:
        claims = verify_google_id_token(payload.id_token)
        return _issue_session_token("google", claims, request)
    except AuthError as exc:
        record_security_event(
            "login_failed", "google", str(exc), ip_address=_client_ip(request), user_agent=_client_user_agent(request)
        )
        raise HTTPException(status_code=401, detail=str(exc)) from exc


@app.post("/auth/github")
def auth_github(payload: GitHubSignInRequest, request: Request):
    try:
        claims = exchange_github_code_for_user(payload.code)
        return _issue_session_token("github", claims, request)
    except AuthError as exc:
        record_security_event(
            "login_failed", "github", str(exc), ip_address=_client_ip(request), user_agent=_client_user_agent(request)
        )
        raise HTTPException(status_code=401, detail=str(exc)) from exc


@app.post("/auth/microsoft")
def auth_microsoft(payload: MicrosoftSignInRequest, request: Request):
    try:
        claims = exchange_microsoft_code_for_user(payload.code, payload.redirect_uri)
        return _issue_session_token("microsoft", claims, request)
    except AuthError as exc:
        record_security_event(
            "login_failed", "microsoft", str(exc), ip_address=_client_ip(request), user_agent=_client_user_agent(request)
        )
        raise HTTPException(status_code=401, detail=str(exc)) from exc


@app.post("/auth/dev")
def auth_dev(request: Request):
    """開発用: DEV_BYPASS_USER_ID設定時のみ、ブラウザのログイン画面からワンクリックで
    その固定ユーザーとしてのトークンを取得できる(本番(IS_PRODUCTION)では
    設定ミスがあっても常に404にする)。

    このMac自身(ループバック)からのアクセスでなければ、同じLAN上の他端末からでも
    404にする(get_current_userのX-Dev-User-Idバイパスと同じ制限)。
    """
    if not DEV_BYPASS_USER_ID or IS_PRODUCTION or not _is_same_machine_request(request):
        raise HTTPException(status_code=404, detail="not found")
    return {"token": create_app_token(DEV_BYPASS_USER_ID, get_token_version(DEV_BYPASS_USER_ID))}


def _normalize_email(email: str) -> str:
    return email.strip().lower()


def _generate_login_code() -> str:
    """メール+コードログイン用の、紙にメモしやすい12桁(16進数)の乱数コードを生成する。"""
    return secrets.token_hex(6)


# ログインコードのハッシュに使うpepper(サーバー側だけが知る秘密鍵)。専用の
# CODE_HASH_PEPPERが未設定の場合はJWT_SECRETから決定的に導出する(運用者が鍵管理の
# 手間を増やさずに済むように)。単純なSHA256だとDBダンプだけでオフライン総当たりが
# 可能になってしまう(コードは12桁16進数=48bitで、pepperなしでは高速に全数探索できる)ため、
# pepper付きのHMACにすることでDB漏洩だけでは総当たりできないようにする。
_CODE_HASH_PEPPER = os.getenv("CODE_HASH_PEPPER", "").strip()
if not _CODE_HASH_PEPPER:
    _CODE_HASH_PEPPER = hashlib.sha256(f"code-hash-pepper:{JWT_SECRET_FOR_PEPPER}".encode("utf-8")).hexdigest()


def _hash_code(code: str) -> str:
    return hmac.new(_CODE_HASH_PEPPER.encode("utf-8"), code.strip().encode("utf-8"), hashlib.sha256).hexdigest()


def _is_code_expired(code_issued_at: str) -> bool:
    if CODE_LOGIN_TTL_SECONDS <= 0:
        return False
    issued = datetime.fromisoformat(code_issued_at)
    if issued.tzinfo is None:
        issued = issued.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - issued).total_seconds() > CODE_LOGIN_TTL_SECONDS


def _require_mail_configured() -> None:
    """本番でSMTP未設定のまま「送信しました」と嘘をつかないためのガード。

    ローカル開発ではSMTP未設定でもログ出力にフォールバックして動作確認できるままにし、
    本番(RENDER環境変数あり)でのみ、設定漏れを503で即座に気づけるようにする。
    """
    if IS_PRODUCTION and not is_mail_configured():
        raise HTTPException(
            status_code=503,
            detail="メール送信が設定されていません(SMTP_HOST/SMTP_USER/SMTP_PASSWORD未設定)。管理者に連絡してください。",
        )


def _send_login_code_email(email: str, subject: str, body: str) -> None:
    """ログインコードのメールを送る。SMTPの失敗(認証エラー、送信元の拒否、接続できない等)を
    500のままにせず、原因の種類をログに残して、利用者には再試行を促す503を返す。
    コードはDBに保存済みなので、再発行(「コードを忘れた」)でやり直せる。"""
    try:
        send_email(email, subject, body)
    except (smtplib.SMTPException, OSError) as exc:
        # 例外の型とSMTPの応答コードだけを出す(本文やパスワードはログに出さない)
        logger.error("ログインコードのメール送信に失敗しました: %s %s", type(exc).__name__, getattr(exc, "smtp_code", ""))
        raise HTTPException(
            status_code=503,
            detail="ログインコードのメールを送れませんでした。時間をおいて「ログインコードを忘れた」から再発行してください。",
        ) from exc


@app.post("/auth/code/signup")
def auth_code_signup(payload: CodeSignupRequest, request: Request):
    """メールアドレスだけで新規アカウントを作り、ログイン用の乱数コードを発行する。

    コードはメール(SMTP未設定時はログ出力)でのみ届け、APIレスポンスには含めない。
    画面や通信ログにコードが残らないようにするため。

    重要: この時点ではまだセッショントークンを発行しない。発行してしまうと、
    メールを受信できない攻撃者が「他人のメールアドレス」を指定して叩くだけで
    (相手はまだ会員登録していない前提)、コードを一切知らずにそのメールアドレス
    宛のアカウントへ即ログインできてしまう(なりすまし)。実際にコードが
    メールボックスに届いたことを本人が確認できて初めて、/auth/code/login で
    トークンを発行する。

    また、既に登録済みのメールアドレスかどうかもレスポンスで漏らさない(以前は409を
    返しており、外部から「このメールアドレスは登録済みかどうか」を調べられてしまう
    account enumerationの経路になっていた)。登録済みの場合は/auth/code/reissueと
    同様にコードを再発行して同じ文面のメールを送るだけにする。
    """
    email = _normalize_email(payload.email)
    if "@" not in email or len(email) < 3:
        raise HTTPException(status_code=400, detail="有効なメールアドレスを入力してください")

    _enforce_code_auth_rate_limit(email)
    _enforce_code_auth_ip_rate_limit(_client_ip(request))
    _require_mail_configured()

    # 招待コードは、アカウントを作る前に確かめる(間違いを登録前に直してもらうため)
    referral = _validate_referral_code(payload.referral_code) if (payload.referral_code or "").strip() else None
    if referral and (referral.get("owner_email") or "").lower() == email.lower():
        raise HTTPException(status_code=400, detail="ご自身の招待コードは使えません。")

    code = _generate_login_code()
    existing = get_code_login_by_email(email)
    if existing:
        # 既存のアカウントには招待コードを付けない(登録済みかどうかを外に漏らさないよう、黙って無視する)
        update_code_login_hash(existing["user_id"], _hash_code(code))
    else:
        user_id = f"code:{uuid.uuid4().hex}"
        create_code_login(user_id, email, _hash_code(code))
        upsert_user(user_id, email)
        if referral:
            _apply_referral(user_id, email, referral, request, payload.device_id, payload.platform)

    _send_login_code_email(
        email,
        "【THYNORA】ログインコードの発行",
        f"あなたのログインコードは次の通りです:\n\n{code}\n\n"
        "このコードはログインに必要です。他人に教えず、紙などに控えて安全に保管してください。",
    )

    return {"message": "ログインコードをメールで送信しました。届いたコードでログインしてください。"}


@app.post("/auth/guest")
def auth_guest(request: Request):
    """登録せずに試すためのゲストアカウントを作り、セッショントークンを返す(メールアドレス不要)。

    App Storeの審査要件(5.1.1(v))で、アカウントが必須ではない機能はログインなしで使えるようにする。
    ゲストは使える量が少なく(PLAN_TOKEN_QUOTAS["guest"])、データはこの端末のログイン状態に結びつく。
    """
    ip_address = _client_ip(request)
    _enforce_code_auth_ip_rate_limit(ip_address)
    if ip_address and count_security_events_from_ip("guest_created", ip_address) >= GUEST_SIGNUPS_PER_IP_PER_DAY:
        raise HTTPException(status_code=429, detail="ゲストの作成が多すぎます。時間をおくか、メールアドレスで登録してください。")
    user_id = f"guest:{uuid.uuid4().hex}"
    upsert_user(user_id, None)
    set_plan(user_id, "guest")
    record_security_event(
        "guest_created", user_id, "ゲスト", ip_address=ip_address, user_agent=_client_user_agent(request)
    )
    return {"token": create_app_token(user_id, get_token_version(user_id))}


@app.post("/auth/code/login")
def auth_code_login(payload: CodeLoginRequest, request: Request):
    """ログインコードを検証する。MFAが有効なアカウントには、セッショントークンの代わりに
    短命の仮認証トークンを返し、/auth/mfa/verify で認証アプリのコードを確認してから発行する。"""
    email = _normalize_email(payload.email)
    ip_address = _client_ip(request)
    user_agent = _client_user_agent(request)
    _enforce_code_auth_rate_limit(email)
    _enforce_not_locked(email)

    record = get_code_login_by_email(email)
    if not record or not hmac.compare_digest(record["code_hash"], _hash_code(payload.code)):
        _register_login_failure(email)
        record_security_event("login_failed", email, "ログインコード不一致", ip_address=ip_address, user_agent=user_agent)
        raise HTTPException(status_code=401, detail="メールアドレスまたはコードが正しくありません")

    if email != APP_REVIEW_EMAIL and _is_code_expired(record["code_issued_at"]):
        _register_login_failure(email)
        record_security_event("login_failed", email, "ログインコード期限切れ", ip_address=ip_address, user_agent=user_agent)
        raise HTTPException(
            status_code=401,
            detail="ログインコードの有効期限が切れました。「ログインコードを忘れた」から再発行してください。",
        )

    user_id = record["user_id"]
    if is_mfa_enabled(user_id):
        return {"mfa_required": True, "mfa_token": create_mfa_token(user_id)}

    _clear_login_failures(email)
    record_security_event("login_success", user_id, "ログインコード", ip_address=ip_address, user_agent=user_agent)
    return {"token": create_app_token(user_id, get_token_version(user_id))}


@app.post("/auth/mfa/verify")
def auth_mfa_verify(payload: MfaVerifyRequest, request: Request):
    """仮認証トークン+認証アプリの6桁コードで、本物のセッショントークンを発行する。

    一次認証(メール+ログインコード、またはApple/Google/GitHub)がMFA必須の
    アカウントで成功した後、共通してここに合流する。
    """
    try:
        user_id = decode_mfa_token(payload.mfa_token)
    except AuthError as exc:
        raise HTTPException(status_code=401, detail="認証の有効期限が切れました。最初からやり直してください。") from exc

    ip_address = _client_ip(request)
    user_agent = _client_user_agent(request)
    lock_key = get_user_email(user_id) or user_id
    _enforce_not_locked(lock_key)

    enrollment = get_mfa_enrollment(user_id)
    if not enrollment or not enrollment["enabled"]:
        raise HTTPException(status_code=400, detail="このアカウントでは多要素認証が有効になっていません")

    if not verify_mfa_code(enrollment["secret"], payload.code):
        _register_login_failure(lock_key)
        record_security_event("mfa_failed", user_id, "認証アプリのコード不一致", ip_address=ip_address, user_agent=user_agent)
        raise HTTPException(status_code=401, detail="認証アプリのコードが正しくありません")

    _clear_login_failures(lock_key)
    first_factor = PROVIDER_LABELS.get(user_id.split(":", 1)[0], "ログインコード")
    record_security_event(
        "login_success", user_id, f"{first_factor}+認証アプリ", ip_address=ip_address, user_agent=user_agent
    )
    return {"token": create_app_token(user_id, get_token_version(user_id))}


@app.post("/auth/code/reissue")
def auth_code_reissue(payload: CodeReissueRequest, request: Request):
    """コードを忘れた場合、新しいコードを生成してメールで送り直す(古いコードは失効する)。

    登録の有無を外部に漏らさないため、メールが未登録でも同じレスポンスを返す。
    """
    email = _normalize_email(payload.email)
    _enforce_code_auth_rate_limit(email)
    _enforce_code_auth_ip_rate_limit(_client_ip(request))
    _require_mail_configured()

    record = get_code_login_by_email(email)
    if record:
        new_code = _generate_login_code()
        update_code_login_hash(record["user_id"], _hash_code(new_code))
        _send_login_code_email(
            email,
            "【THYNORA】ログインコードの再発行",
            f"新しいログインコードは次の通りです:\n\n{new_code}\n\n"
            "以前のコードは無効になりました。他人に教えず、紙などに控えて安全に保管してください。",
        )

    return {"message": "このメールアドレスが登録されていれば、新しいコードを送信しました。"}


@app.post("/generate")
async def generate(
    topic: str = Form(...),
    field: str = Form("一般"),
    target_length: Optional[str] = Form(default=None),
    private: bool = Form(False),
    reference_files: Optional[List[UploadFile]] = File(default=None),
    format_file: Optional[UploadFile] = File(default=None),
    lang: str = Form("ja"),
    user_id: str = Depends(get_current_user),
):
    _enforce_generate_rate_limit(user_id)
    lang = normalize_lang(lang)

    if not topic or not topic.strip():
        raise HTTPException(status_code=400, detail="topic is required")
    if len(topic) > MAX_TOPIC_LENGTH:
        raise HTTPException(status_code=400, detail=f"topicは{MAX_TOPIC_LENGTH}文字以内で入力してください")

    entitlement = get_or_create_entitlement(user_id)
    quota = PLAN_TOKEN_QUOTAS.get(entitlement["plan"], PLAN_TOKEN_QUOTAS["free"])
    if entitlement["tokens_used"] >= quota:
        raise HTTPException(
            status_code=402,
            detail="今月のトークン上限に達しました。プランのアップグレードは近日対応予定です。",
        )

    # 初回プロンプト(まだ分量が指定されていないリクエスト)には、
    # 生成前にアウトラインではなく分量選択の質問を返す。ただし「いいね」のような
    # 実質的な依頼を含まない感嘆文だけの場合は、質問を挟まず短く受け流す。
    if not target_length:
        brush_off = brush_off_if_exclamation(topic)
        usage = brush_off.pop("_token_usage", {"input_tokens": 0, "output_tokens": 0})
        add_token_usage(user_id, usage["input_tokens"] + usage["output_tokens"])
        if brush_off["reply"]:
            return {"type": "brush_off", "message": brush_off["reply"]}

        return {
            "type": "length_question",
            "message": _LENGTH_QUESTION_MESSAGE.get(lang, _LENGTH_QUESTION_MESSAGE["ja"]),
            "options": _length_options(lang),
        }

    if target_length not in LENGTH_OPTION_KEYS:
        raise HTTPException(status_code=400, detail="invalid target_length")

    reference_notes = ""
    if reference_files:
        notes = [await _describe_upload(f) for f in reference_files if f.filename]
        reference_notes = "\n\n".join(notes)

    format_notes = ""
    if format_file and format_file.filename:
        format_notes = await _describe_upload(format_file)

    outline = generate_outline(topic, field, reference_notes, format_notes, target_length, lang)
    outline = _attach_literature(outline)

    usage = outline.pop("_token_usage", {"input_tokens": 0, "output_tokens": 0})
    add_token_usage(user_id, usage["input_tokens"] + usage["output_tokens"])

    outline["type"] = "outline"
    outline["id"] = save_generation(user_id, topic, field, target_length, outline, is_private=private)
    outline["is_private"] = private
    return outline


@app.post("/generate/body")
def generate_body(payload: PaperBodyRequest, user_id: str = Depends(get_current_user)):
    """既に生成済みのアウトライン(タイトル・中心の問い・節構成・引用文献)から、
    実際に読める論文の本文(Markdown)を生成する。/generateと同じレート制限・
    トークンクォータを共有する(いずれもClaude APIを呼ぶコストのかかる操作のため)。
    """
    _enforce_generate_rate_limit(user_id)

    if not payload.title.strip():
        raise HTTPException(status_code=400, detail="title is required")
    if not payload.sections:
        raise HTTPException(status_code=400, detail="sections is required")

    entitlement = get_or_create_entitlement(user_id)
    quota = PLAN_TOKEN_QUOTAS.get(entitlement["plan"], PLAN_TOKEN_QUOTAS["free"])
    if entitlement["tokens_used"] >= quota:
        raise HTTPException(
            status_code=402,
            detail="今月のトークン上限に達しました。プランのアップグレードは近日対応予定です。",
        )

    result = generate_paper_body(
        payload.title.strip(),
        payload.research_question,
        payload.sections,
        payload.target_length,
        normalize_lang(payload.lang),
    )

    usage = result.pop("_token_usage", {"input_tokens": 0, "output_tokens": 0})
    add_token_usage(user_id, usage["input_tokens"] + usage["output_tokens"])

    # AIが本文を1文字も返さなかった場合(出力の上限を思考に使い切った等)に200で空を返すと、
    # 画面は何も表示せずボタンに戻るだけになり、利用者には失敗が分からない。明示的にエラーにする。
    if not (result.get("body") or "").strip():
        logger.warning("本文の生成結果が空でした(title=%r, tokens=%s)", payload.title[:50], usage)
        raise HTTPException(
            status_code=502,
            detail="本文を生成できませんでした。時間をおいて、もう一度お試しください。",
        )

    return result


@app.post("/course-chat")
def course_chat(payload: CourseChatRequest, user_id: str = Depends(get_current_user)):
    _enforce_course_chat_rate_limit(user_id)

    if not payload.university.strip() or not payload.faculty.strip():
        raise HTTPException(status_code=400, detail="university and faculty are required")
    if not payload.messages:
        raise HTTPException(status_code=400, detail="messages is required")

    entitlement = get_or_create_entitlement(user_id)
    quota = PLAN_TOKEN_QUOTAS.get(entitlement["plan"], PLAN_TOKEN_QUOTAS["free"])
    if entitlement["tokens_used"] >= quota:
        raise HTTPException(
            status_code=402,
            detail="今月のトークン上限に達しました。プランのアップグレードは近日対応予定です。",
        )

    # 直近の発言が「いいね」のような、実質的な依頼を含まない感嘆文・相槌だけの場合は、
    # 授業内容の回答フロー(検索・履歴保存を含む)に入らず短く受け流す。
    last_message = payload.messages[-1]
    if last_message.role == "user":
        brush_off = brush_off_if_exclamation(last_message.content)
        brush_off_usage = brush_off.pop("_token_usage", {"input_tokens": 0, "output_tokens": 0})
        add_token_usage(user_id, brush_off_usage["input_tokens"] + brush_off_usage["output_tokens"])
        if brush_off["reply"]:
            return {"answer": brush_off["reply"]}

    result = answer_course_question(
        payload.university.strip(),
        payload.faculty.strip(),
        payload.department,
        [m.model_dump() for m in payload.messages],
        normalize_lang(payload.lang),
    )

    usage = result.pop("_token_usage", {"input_tokens": 0, "output_tokens": 0})
    add_token_usage(user_id, usage["input_tokens"] + usage["output_tokens"])

    university = payload.university.strip()
    faculty = payload.faculty.strip()
    title = f"{university} / {faculty}"
    history_payload = {
        "university": university,
        "faculty": faculty,
        "department": payload.department,
        "messages": [m.model_dump() for m in payload.messages] + [{"role": "assistant", "content": result["answer"]}],
    }
    if payload.history_id and update_history_entry(user_id, payload.history_id, "logic-guide", title, history_payload):
        result["history_id"] = payload.history_id
    else:
        entry = save_history_entry(user_id, "logic-guide", title, history_payload)
        result["history_id"] = entry["id"]

    return result


def _validate_ai_agents_profile(level: str, role: str, categories: List[str], regions: Dict[str, str]) -> None:
    """/ai-agents-chatと/ai-agents-subscriptionで共通のプロフィールバリデーション。"""
    if level not in LEVEL_LABELS:
        raise HTTPException(status_code=400, detail="invalid level")
    if role not in ROLE_LABELS:
        raise HTTPException(status_code=400, detail="invalid role")
    if not categories or any(cat not in CATEGORY_LABELS for cat in categories):
        raise HTTPException(status_code=400, detail="invalid categories")
    if len(set(categories)) != len(categories):
        raise HTTPException(status_code=400, detail="duplicate categories")
    for cat in categories:
        region = regions.get(cat)
        if region not in REGIONS_BY_CATEGORY.get(cat, []):
            raise HTTPException(status_code=400, detail="invalid regions")


def _ai_agents_title(categories: List[str], regions: Dict[str, str]) -> str:
    return " / ".join(f"{CATEGORY_LABELS[cat]}・{REGION_LABELS[regions[cat]]}" for cat in categories)


@app.post("/ai-agents-chat")
def ai_agents_chat(payload: AiAgentsChatRequest, user_id: str = Depends(get_current_user)):
    """AIエージェント: ユーザープロファイル(知識レベル・属性・目的)と選択カテゴリー
    (Economics/Finance、複数選択可)・地域/市場を踏まえて、経済・金融の状況を
    パーソナライズして解説するチャット。/course-chatと同じ方針(レート制限・
    トークンクォータ・感嘆文の受け流し・mode-historyへの保存)で実装する。
    """
    _enforce_ai_agents_chat_rate_limit(user_id)

    _validate_ai_agents_profile(payload.level, payload.role, payload.categories, payload.regions)
    if not payload.messages:
        raise HTTPException(status_code=400, detail="messages is required")

    entitlement = get_or_create_entitlement(user_id)
    quota = PLAN_TOKEN_QUOTAS.get(entitlement["plan"], PLAN_TOKEN_QUOTAS["free"])
    if entitlement["tokens_used"] >= quota:
        raise HTTPException(
            status_code=402,
            detail="今月のトークン上限に達しました。プランのアップグレードは近日対応予定です。",
        )

    # 直近の発言が「いいね」のような、実質的な依頼を含まない感嘆文・相槌だけの場合は、
    # 解説の回答フロー(履歴保存を含む)に入らず短く受け流す。
    last_message = payload.messages[-1]
    if last_message.role == "user":
        brush_off = brush_off_if_exclamation(last_message.content)
        brush_off_usage = brush_off.pop("_token_usage", {"input_tokens": 0, "output_tokens": 0})
        add_token_usage(user_id, brush_off_usage["input_tokens"] + brush_off_usage["output_tokens"])
        if brush_off["reply"]:
            return {"answer": brush_off["reply"]}

    result = answer_finance_economics_question(
        payload.level,
        payload.role,
        payload.purpose.strip(),
        payload.categories,
        payload.regions,
        [m.model_dump() for m in payload.messages],
        normalize_lang(payload.lang),
    )

    usage = result.pop("_token_usage", {"input_tokens": 0, "output_tokens": 0})
    add_token_usage(user_id, usage["input_tokens"] + usage["output_tokens"])

    title = _ai_agents_title(payload.categories, payload.regions)
    history_payload = {
        "level": payload.level,
        "role": payload.role,
        "purpose": payload.purpose.strip(),
        "categories": payload.categories,
        "regions": payload.regions,
        "messages": [m.model_dump() for m in payload.messages] + [{"role": "assistant", "content": result["answer"]}],
    }
    if payload.history_id and update_history_entry(user_id, payload.history_id, "ai-agents", title, history_payload):
        result["history_id"] = payload.history_id
    else:
        entry = save_history_entry(user_id, "ai-agents", title, history_payload)
        result["history_id"] = entry["id"]

    return result


@app.get("/ai-agents-subscription")
def get_ai_agents_subscription_status(user_id: str = Depends(get_current_user)):
    """ai-agentsの「毎朝9時にリマインド」設定の現在の状態を返す(未登録ならenabled=false)。"""
    sub = get_ai_agents_subscription(user_id)
    if sub is None:
        return {"enabled": False, "profile": None}
    return {"enabled": sub["enabled"], "profile": sub["profile"]}


@app.post("/ai-agents-subscription")
def set_ai_agents_subscription(payload: AiAgentsSubscriptionRequest, user_id: str = Depends(get_current_user)):
    """ai-agentsのプロフィール設定完了後に「毎朝9時にリマインドしますか?」で
    Yesが選ばれたときに呼ばれる。有効化すると、以後は_ai_agents_report_loopが
    毎朝(JST 9時以降)このプロフィールでレポートを生成し、登録メールアドレスへ送る。
    """
    _validate_ai_agents_profile(payload.level, payload.role, payload.categories, payload.regions)
    if payload.enabled and not get_user_email(user_id):
        raise HTTPException(
            status_code=400,
            detail="メールアドレスが未登録のため、メールでのリマインドを有効化できません。",
        )

    profile = {
        "level": payload.level,
        "role": payload.role,
        "purpose": payload.purpose.strip(),
        "categories": payload.categories,
        "regions": payload.regions,
        "lang": normalize_lang(payload.lang),
    }
    upsert_ai_agents_subscription(user_id, payload.enabled, profile)
    return {"enabled": payload.enabled}


@app.post("/literature/translate")
def translate_literature_titles(payload: TranslateTitlesRequest, user_id: str = Depends(get_current_user)):
    """関連文献パネルの言語セレクタから呼ばれ、文献タイトルの一覧をまとめて翻訳する。
    Claude APIを呼ぶため、/course-chatと同様にレート制限・トークンクォータを適用する。
    """
    _enforce_translate_rate_limit(user_id)

    if not payload.titles:
        raise HTTPException(status_code=400, detail="titles is required")
    if payload.target_lang not in LANGUAGE_NAMES:
        raise HTTPException(status_code=400, detail="invalid target_lang")

    entitlement = get_or_create_entitlement(user_id)
    quota = PLAN_TOKEN_QUOTAS.get(entitlement["plan"], PLAN_TOKEN_QUOTAS["free"])
    if entitlement["tokens_used"] >= quota:
        raise HTTPException(
            status_code=402,
            detail="今月のトークン上限に達しました。プランのアップグレードは近日対応予定です。",
        )

    result = translate_titles(payload.titles, payload.target_lang)

    usage = result.pop("_token_usage", {"input_tokens": 0, "output_tokens": 0})
    add_token_usage(user_id, usage["input_tokens"] + usage["output_tokens"])

    return result


def _parse_deadline(raw: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="deadlineの形式が正しくありません(ISO8601)") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


@app.post("/tasks")
def tasks_create(payload: TaskCreateRequest, user_id: str = Depends(get_current_user)):
    """タスクの説明(+任意の締切)からAIが所要時間を見積もり、リマインド予定を作成する。

    締切があれば「締切 - 所要時間」を、無ければ「今 + 所要時間」をリマインド時刻にする。
    """
    _enforce_task_rate_limit(user_id)

    description = payload.description.strip()
    if not description:
        raise HTTPException(status_code=400, detail="description is required")

    entitlement = get_or_create_entitlement(user_id)
    quota = PLAN_TOKEN_QUOTAS.get(entitlement["plan"], PLAN_TOKEN_QUOTAS["free"])
    if entitlement["tokens_used"] >= quota:
        raise HTTPException(
            status_code=402,
            detail="今月のトークン上限に達しました。プランのアップグレードは近日対応予定です。",
        )

    deadline_dt = _parse_deadline(payload.deadline) if payload.deadline else None

    result = estimate_task_duration(description, normalize_lang(payload.lang))
    usage = result.pop("_token_usage", {"input_tokens": 0, "output_tokens": 0})
    add_token_usage(user_id, usage["input_tokens"] + usage["output_tokens"])
    estimated_minutes = result["estimated_minutes"]

    now = datetime.now(timezone.utc)
    if deadline_dt is not None:
        remind_at = max(deadline_dt - timedelta(minutes=estimated_minutes), now)
    else:
        remind_at = now + timedelta(minutes=estimated_minutes)

    created = create_task(
        user_id,
        description,
        payload.deadline,
        estimated_minutes,
        remind_at.isoformat(),
        result.get("reasoning", ""),
    )

    save_history_entry(
        user_id,
        "tasks",
        description[:60],
        {
            "description": description,
            "deadline": payload.deadline,
            "estimated_minutes": estimated_minutes,
            "remind_at": remind_at.isoformat(),
            "reasoning": result.get("reasoning", ""),
        },
    )

    return created


@app.get("/tasks")
def tasks_list(user_id: str = Depends(get_current_user)):
    return {"items": list_tasks(user_id)}


@app.put("/tasks/{task_id}/status")
def tasks_update_status(task_id: int, payload: TaskStatusUpdate, user_id: str = Depends(get_current_user)):
    if payload.status not in ("pending", "done"):
        raise HTTPException(status_code=400, detail="invalid status")
    if not set_task_status(user_id, task_id, payload.status):
        raise HTTPException(status_code=404, detail="task not found")
    return {"status": "ok"}


@app.delete("/tasks/{task_id}")
def tasks_delete(task_id: int, user_id: str = Depends(get_current_user)):
    if not delete_task(user_id, task_id):
        raise HTTPException(status_code=404, detail="task not found")
    return {"status": "deleted"}


def _content_disposition(filename: str) -> str:
    """日本語ファイル名を含むContent-Disposition値を組み立てる(RFC 5987)。"""
    return f"attachment; filename*=UTF-8''{quote(filename)}"


@app.post("/task-generator")
def task_generator(payload: TaskGeneratorRequest, user_id: str = Depends(get_current_user)):
    """課題の説明文から、実際に提出できる成果物(文章またはExcelファイル)を生成する。

    kind="excel"の場合はJSONではなく.xlsxファイルそのものをレスポンスとして返す。
    """
    _enforce_task_generator_rate_limit(user_id)
    lang = normalize_lang(payload.lang)

    description = payload.description.strip()
    if not description:
        raise HTTPException(status_code=400, detail="description is required")
    if payload.kind not in ("text", "excel"):
        raise HTTPException(status_code=400, detail="invalid kind")

    entitlement = get_or_create_entitlement(user_id)
    quota = PLAN_TOKEN_QUOTAS.get(entitlement["plan"], PLAN_TOKEN_QUOTAS["free"])
    if entitlement["tokens_used"] >= quota:
        raise HTTPException(
            status_code=402,
            detail="今月のトークン上限に達しました。プランのアップグレードは近日対応予定です。",
        )

    if payload.kind == "excel":
        result = generate_task_spreadsheet(description, lang)
        usage = result.pop("_token_usage", {"input_tokens": 0, "output_tokens": 0})
        add_token_usage(user_id, usage["input_tokens"] + usage["output_tokens"])

        spec = result["spec"]
        xlsx_bytes = build_xlsx_bytes(spec)
        filename = f"{(spec.get('filename') or '課題').strip()}.xlsx"

        save_history_entry(
            user_id,
            "task-generator",
            description[:60],
            {"kind": "excel", "description": description, "spec": spec, "filename": filename},
        )

        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": _content_disposition(filename)},
        )

    result = generate_task_text(description, lang)
    usage = result.pop("_token_usage", {"input_tokens": 0, "output_tokens": 0})
    add_token_usage(user_id, usage["input_tokens"] + usage["output_tokens"])

    save_history_entry(
        user_id,
        "task-generator",
        description[:60],
        {"kind": "text", "description": description, "content": result["content"]},
    )

    return {"kind": "text", "content": result["content"]}


@app.post("/study-notes")
async def study_notes(
    text: str = Form(""),
    focus: str = Form(""),
    file: Optional[UploadFile] = File(default=None),
    lang: str = Form("ja"),
    user_id: str = Depends(get_current_user),
):
    """レポート・資料(貼り付けテキストまたはファイル)を分析し、暗記すべき要点と
    全体の流れ・復習用の質問を整理して返す。
    """
    _enforce_study_notes_rate_limit(user_id)
    lang = normalize_lang(lang)

    if len(focus) > MAX_STUDY_NOTES_FOCUS_LENGTH:
        raise HTTPException(
            status_code=400, detail=f"focusは{MAX_STUDY_NOTES_FOCUS_LENGTH}文字以内で入力してください"
        )

    document_text = text.strip()
    if file and file.filename:
        file_text = await _extract_study_notes_file_text(file)
        document_text = f"{document_text}\n\n{file_text}".strip() if document_text else file_text

    if not document_text:
        raise HTTPException(status_code=400, detail="text or file is required")

    entitlement = get_or_create_entitlement(user_id)
    quota = PLAN_TOKEN_QUOTAS.get(entitlement["plan"], PLAN_TOKEN_QUOTAS["free"])
    if entitlement["tokens_used"] >= quota:
        raise HTTPException(
            status_code=402,
            detail="今月のトークン上限に達しました。プランのアップグレードは近日対応予定です。",
        )

    result = generate_study_notes(document_text[:STUDY_NOTES_MAX_CHARS], focus.strip(), lang)
    usage = result.pop("_token_usage", {"input_tokens": 0, "output_tokens": 0})
    add_token_usage(user_id, usage["input_tokens"] + usage["output_tokens"])

    label = file.filename if file and file.filename else document_text[:40]
    save_history_entry(user_id, "study-notes", label[:60], {"label": label, "content": result["content"]})

    return {"content": result["content"]}


@app.get("/history")
def history(
    limit: int = 50,
    q: Optional[str] = None,
    scope: Optional[str] = None,
    user_id: str = Depends(get_current_user),
):
    limit = max(1, min(limit, HISTORY_PAGE_SIZE_MAX))
    return {"items": list_generations(user_id, limit=limit, q=q, only_private=(scope == "private"))}


@app.get("/history/{generation_id}")
def history_detail(generation_id: int, user_id: str = Depends(get_current_user)):
    record = get_generation(user_id, generation_id)
    if record is None:
        raise HTTPException(status_code=404, detail="generation not found")
    return record


@app.delete("/history/{generation_id}")
def history_delete(generation_id: int, user_id: str = Depends(get_current_user)):
    if not delete_generation(user_id, generation_id):
        raise HTTPException(status_code=404, detail="generation not found")
    return {"status": "deleted"}


@app.put("/history/{generation_id}/private")
def history_set_private(generation_id: int, payload: PrivacyUpdate, user_id: str = Depends(get_current_user)):
    if not set_generation_privacy(user_id, generation_id, payload.is_private):
        raise HTTPException(status_code=404, detail="generation not found")
    return {"status": "ok"}


# outline以外の5モード(logic-guide/task-generator/study-notes/tasks/ai-agents)共通の履歴。
# outlineだけスレッド(セッション)を再構築する専用UIを持つので/historyのまま独立させ、
# こちらはどのタブを選んでも同じ場所・同じ形で閲覧できる読み取り専用の履歴として使う。
MODE_HISTORY_MODES = {"logic-guide", "task-generator", "study-notes", "tasks", "ai-agents"}


@app.get("/mode-history")
def mode_history(
    mode: str,
    limit: int = 50,
    q: Optional[str] = None,
    scope: Optional[str] = None,
    user_id: str = Depends(get_current_user),
):
    if mode not in MODE_HISTORY_MODES:
        raise HTTPException(status_code=400, detail="invalid mode")
    limit = max(1, min(limit, HISTORY_PAGE_SIZE_MAX))
    return {"items": list_history_entries(user_id, mode, limit=limit, q=q, only_private=(scope == "private"))}


@app.get("/mode-history/{entry_id}")
def mode_history_detail(entry_id: int, user_id: str = Depends(get_current_user)):
    record = get_history_entry(user_id, entry_id)
    if record is None:
        raise HTTPException(status_code=404, detail="history entry not found")
    return record


@app.get("/mode-history/{entry_id}/download")
def mode_history_download(entry_id: int, user_id: str = Depends(get_current_user)):
    """task-generatorのExcel履歴を、保存しておいたspecから再生成してダウンロードさせる。"""
    record = get_history_entry(user_id, entry_id)
    if record is None or record["mode"] != "task-generator" or record["payload"].get("kind") != "excel":
        raise HTTPException(status_code=404, detail="downloadable file not found")

    spec = record["payload"]["spec"]
    filename = record["payload"].get("filename") or "課題.xlsx"
    xlsx_bytes = build_xlsx_bytes(spec)
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": _content_disposition(filename)},
    )


@app.delete("/mode-history/{entry_id}")
def mode_history_delete(entry_id: int, user_id: str = Depends(get_current_user)):
    if not delete_history_entry(user_id, entry_id):
        raise HTTPException(status_code=404, detail="history entry not found")
    return {"status": "deleted"}


@app.put("/mode-history/{entry_id}/private")
def mode_history_set_private(entry_id: int, payload: PrivacyUpdate, user_id: str = Depends(get_current_user)):
    if not set_history_entry_privacy(user_id, entry_id, payload.is_private):
        raise HTTPException(status_code=404, detail="history entry not found")
    return {"status": "ok"}


@app.get("/auth/mfa/status")
def auth_mfa_status(user_id: str = Depends(get_current_user)):
    enrollment = get_mfa_enrollment(user_id)
    return {
        "enabled": bool(enrollment and enrollment["enabled"]),
        "pending": bool(enrollment and not enrollment["enabled"]),
    }


@app.post("/auth/mfa/setup")
def auth_mfa_setup(user_id: str = Depends(get_current_user)):
    """認証アプリに登録するシークレットを発行する(この時点ではまだ有効化されない)。"""
    if is_mfa_enabled(user_id):
        raise HTTPException(status_code=409, detail="多要素認証は既に有効です。変更するには一度無効にしてください。")

    secret = generate_mfa_secret()
    set_mfa_secret(user_id, secret)
    account_name = get_user_email(user_id) or user_id
    return {"secret": secret, "otpauth_url": mfa_provisioning_uri(secret, account_name)}


@app.post("/auth/mfa/confirm")
def auth_mfa_confirm(payload: MfaCodeRequest, user_id: str = Depends(get_current_user)):
    """認証アプリが正しく登録できたことをコードで確認してから有効化する(登録ミスによる締め出し防止)。"""
    enrollment = get_mfa_enrollment(user_id)
    if not enrollment:
        raise HTTPException(status_code=400, detail="先に /auth/mfa/setup でシークレットを発行してください")
    if enrollment["enabled"]:
        raise HTTPException(status_code=409, detail="多要素認証は既に有効です")

    if not verify_mfa_code(enrollment["secret"], payload.code):
        record_security_event("mfa_confirm_failed", user_id, "有効化時のコード不一致")
        raise HTTPException(status_code=400, detail="認証アプリのコードが正しくありません。時刻が合っているか確認してください。")

    enable_mfa(user_id)
    record_security_event("mfa_enabled", user_id)
    # MFAを有効化した以上、それ以前に発行された(盗まれている可能性のある)セッションは
    # 全て無効化する。今このリクエストをしているセッション自身はログアウトさせたくない
    # ので、新しいバージョンのトークンをその場で発行し直して返す。
    new_version = bump_token_version(user_id)
    return {"enabled": True, "token": create_app_token(user_id, new_version)}


@app.post("/auth/mfa/disable")
def auth_mfa_disable(payload: MfaCodeRequest, user_id: str = Depends(get_current_user)):
    """無効化には現在有効なコードを要求する(セッションを盗まれただけでは解除できないようにする)。"""
    enrollment = get_mfa_enrollment(user_id)
    if not enrollment:
        raise HTTPException(status_code=400, detail="多要素認証は設定されていません")

    if enrollment["enabled"] and not verify_mfa_code(enrollment["secret"], payload.code):
        record_security_event("mfa_disable_failed", user_id, "無効化時のコード不一致")
        raise HTTPException(status_code=401, detail="認証アプリのコードが正しくありません")

    delete_mfa(user_id)
    record_security_event("mfa_disabled", user_id)
    # 有効化時と同様、MFA設定変更は既存セッションを全て無効化する
    # (このリクエスト自身のセッションだけは新トークンを発行して継続させる)。
    new_version = bump_token_version(user_id)
    return {"enabled": False, "token": create_app_token(user_id, new_version)}


@app.post("/auth/logout-all")
def auth_logout_all(user_id: str = Depends(get_current_user)):
    """このアカウントで発行済みの全セッション(他端末・盗まれた可能性のあるトークン含む)を
    無効化する。呼び出し元自身のセッションだけ、新しいトークンを発行して継続させる。
    """
    new_version = bump_token_version(user_id)
    record_security_event("logout_all", user_id, "全端末からログアウト")
    return {"token": create_app_token(user_id, new_version)}


@app.get("/auth/security-events")
def auth_security_events(user_id: str = Depends(get_current_user)):
    """自分のアカウントに関する直近のセキュリティイベント(ログイン失敗・ロック・MFA変更)。"""
    events = list_security_events(user_id)
    email = get_user_email(user_id)
    if email:
        events += list_security_events(email)
    events.sort(key=lambda e: e["id"], reverse=True)
    return {"items": events[:20]}


@app.get("/me")
def me(user_id: str = Depends(get_current_user)):
    entitlement = get_or_create_entitlement(user_id)
    quota = PLAN_TOKEN_QUOTAS.get(entitlement["plan"], PLAN_TOKEN_QUOTAS["free"])
    acceptance = get_latest_terms_acceptance(user_id)
    return {
        **entitlement,
        "tokens_quota": quota,
        "is_admin": _is_admin(user_id),
        "is_guest": user_id.startswith("guest:"),
        "current_terms_version": CURRENT_TERMS_VERSION,
        "terms_version": acceptance["terms_version"] if acceptance else None,
        "terms_accepted_at": acceptance["accepted_at"] if acceptance else None,
    }


class TermsAcceptanceRequest(BaseModel):
    version: str


@app.post("/me/terms-acceptance")
def accept_terms(payload: TermsAcceptanceRequest, user_id: str = Depends(get_current_user)):
    if payload.version != CURRENT_TERMS_VERSION:
        raise HTTPException(status_code=409, detail="The terms version has changed; reload and review the current terms")
    return record_terms_acceptance(user_id, payload.version)


@app.delete("/me")
def delete_me(user_id: str = Depends(get_current_user)):
    """アカウントと関連データを完全に削除する(アプリストアのアカウント削除要件)。

    有料契約があれば先にStripeで解約する。解約に失敗した場合はデータを消さず502を返す
    (契約だけ残って課金され続ける状態を避けるため)。削除後はこのユーザーのトークンは使えない。
    """
    entitlement = get_or_create_entitlement(user_id)
    customer_id = entitlement.get("stripe_customer_id")
    if customer_id and stripe.api_key:
        try:
            for status in ("active", "trialing", "past_due", "unpaid"):
                subscriptions = stripe.Subscription.list(customer=customer_id, status=status, limit=100)
                for subscription in subscriptions.auto_paging_iter():
                    stripe.Subscription.cancel(subscription.id)
        except stripe.error.StripeError as exc:
            raise HTTPException(status_code=502, detail=f"契約の解約に失敗したため、アカウントを削除できませんでした: {exc}") from exc

    delete_user_account(user_id)
    record_security_event("account_deleted", user_id)
    return {"deleted": True}


@app.get("/admin/overview")
def admin_overview(_admin_user_id: str = Depends(require_admin)):
    """運営者向け管理ダッシュボード用の集計値(ユーザー数・プラン内訳・利用量・生成件数など)。

    ADMIN_EMAILS/ADMIN_USER_IDSのいずれにも該当しないユーザーは403になる。
    """
    return get_admin_overview()


ADMIN_LOGIN_LOG_PAGE_SIZE_MAX = 200


@app.get("/admin/logins")
def admin_logins(
    limit: int = 50,
    offset: int = 0,
    event_type: Optional[str] = None,
    q: Optional[str] = None,
    _admin_user_id: str = Depends(require_admin),
):
    """運営者向け「ログイン履歴」。Apple/Google/GitHub/メールコードの全ログイン方式・
    成功/失敗/ロック/MFA関連イベントを、日時降順でページングして返す。

    qはsubject(user_id/メールアドレス)とdetailの部分一致で絞り込む。
    """
    limit = max(1, min(limit, ADMIN_LOGIN_LOG_PAGE_SIZE_MAX))
    offset = max(0, offset)
    items, total = list_login_events(limit=limit, offset=offset, event_type=event_type, q=q)
    return {"items": items, "total": total, "limit": limit, "offset": offset}


ADMIN_PROMPT_LOG_PAGE_SIZE_MAX = 200


@app.get("/admin/prompts/analytics")
def admin_prompts_analytics(_admin_user_id: str = Depends(require_admin)):
    """運営者向け「プロンプト分析」の集計(機能別の利用件数・よく使われる分野・
    頻出キーワード)。個々の会話内容は読まず、平文の要約列だけから集計する。
    """
    return get_prompt_analytics()


@app.get("/admin/prompts")
def admin_prompts(
    limit: int = 50,
    offset: int = 0,
    mode: Optional[str] = None,
    q: Optional[str] = None,
    _admin_user_id: str = Depends(require_admin),
):
    """運営者向け「プロンプト分析」の個別一覧。論文アウトライン生成(outline)・
    授業案内チャット(logic-guide)・AIエージェント(ai-agents)・課題成果物生成
    (task-generator)・レポート要点整理(study-notes)・タスク見積もり(tasks)を
    横断して、日時降順でページングする。

    一覧はプロンプトの要約(topic/title)だけで、会話全文や生成結果は含まない
    (見るには /admin/prompts/{source}/{id} で個別に取得する)。
    """
    limit = max(1, min(limit, ADMIN_PROMPT_LOG_PAGE_SIZE_MAX))
    offset = max(0, offset)
    items, total = list_prompt_entries(limit=limit, offset=offset, mode=mode, q=q)
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@app.get("/admin/prompts/{source}/{entry_id}")
def admin_prompt_detail(source: str, entry_id: int, _admin_user_id: str = Depends(require_admin)):
    """運営者が一覧から選んだ1件だけを復号して返す詳細ビュー(会話全文・生成結果を含む)。

    sourceは'generations'(論文アウトライン)または'history_entries'
    (それ以外の全モード)のいずれか。
    """
    if source not in ("generations", "history_entries"):
        raise HTTPException(status_code=400, detail="invalid source")
    entry = get_prompt_entry_detail(source, entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="not found")
    return entry


@app.post("/activity/ping")
def activity_ping(user_id: str = Depends(get_current_user)):
    """ホーム画面の利用時間グラフ向けに、画面を開いている間の生存確認を1件記録する。

    フロントは60秒おきにこれを呼ぶだけで、Claude APIは呼ばないためトークン消費はない。
    """
    _enforce_activity_ping_rate_limit(user_id)
    record_activity_ping(user_id)
    return {"status": "ok"}


@app.get("/activity/summary")
def activity_summary(granularity: str = "day", user_id: str = Depends(get_current_user)):
    """ホーム画面のグラフ向けに、日('day')/週('week')/年('year')単位の利用時間(分)を返す。"""
    if granularity not in ("day", "week", "year"):
        raise HTTPException(status_code=400, detail="granularity must be one of: day, week, year")
    return {"granularity": granularity, "items": get_activity_summary(user_id, granularity)}



# --- 招待コード(インフルエンサー施策の効果測定) ---
# 流れ: ?ref=CODE のリンク → クリックを記録し、コードを端末に30日保存 → 新規登録時(メール)または
# 登録直後のログイン時(Apple/Google等)にユーザーへ紐づけ → 支払いのWebhookで有料転換と売上を記録。
REFERRAL_CODE_PATTERN = re.compile(r"^[A-Z0-9_-]{3,32}$")
# 登録から何時間以内のアカウントなら招待コードを付けられるか(既存ユーザーが後から特典だけ取るのを防ぐ)
REFERRAL_APPLY_WINDOW_HOURS = int(os.getenv("REFERRAL_APPLY_WINDOW_HOURS", "24"))
# 同じIP・同じ端末から24時間にこの件数以上の招待登録があれば「要注意」として特典を付けない
REFERRAL_BURST_LIMIT = int(os.getenv("REFERRAL_BURST_LIMIT", "3"))
# iPhoneアプリでの招待コード入力と特典。Appleの審査で問題になったら、アプリを作り直さずに0で止められる
REFERRAL_IN_IOS_APP = os.getenv("REFERRAL_ALLOW_IN_IOS_APP", "1").strip() != "0"
REFERRAL_REWARD_PLANS = ("pro", "max")


def normalize_referral_code(raw: Optional[str]) -> str:
    return (raw or "").strip().upper()


def _referral_ip_hash(ip_address: str) -> Optional[str]:
    """IPアドレスは生の値を残さず、サーバーの秘密値を混ぜたハッシュにして比較だけに使う。"""
    if not ip_address:
        return None
    return hmac.new(f"referral:{JWT_SECRET_FOR_PEPPER}".encode(), ip_address.encode(), hashlib.sha256).hexdigest()[:32]


def _clean_device_id(raw: Optional[str]) -> Optional[str]:
    value = (raw or "").strip()
    return value if re.fullmatch(r"[A-Za-z0-9-]{8,64}", value) else None


def _validate_referral_code(raw: Optional[str]) -> dict:
    """コードが使えるか確かめ、使えなければ理由が分かるメッセージの400を返す。"""
    code = normalize_referral_code(raw)
    if not REFERRAL_CODE_PATTERN.match(code):
        raise HTTPException(status_code=400, detail="招待コードの形式が正しくありません(英数字3〜32文字)。")
    record = get_referral_code(code)
    if not record:
        raise HTTPException(status_code=400, detail="この招待コードは存在しません。入力内容を確認してください。")
    if record["disabled_at"]:
        raise HTTPException(status_code=400, detail="この招待コードは現在使えません。")
    if record["expires_at"]:
        expires = datetime.fromisoformat(record["expires_at"])
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires <= datetime.now(timezone.utc):
            raise HTTPException(status_code=400, detail="この招待コードは有効期限が切れています。")
    return record


def _apply_referral(
    user_id: str,
    email: Optional[str],
    referral: dict,
    request: Request,
    device_id: Optional[str],
    platform: Optional[str],
) -> dict:
    """検証済みのコードをユーザーに紐づけ、不正の疑いがなければ特典を付ける。"""
    if referral.get("owner_email") and email and referral["owner_email"].lower() == email.strip().lower():
        raise HTTPException(status_code=400, detail="ご自身の招待コードは使えません。")

    ip_address = _client_ip(request)
    ip_hash = _referral_ip_hash(ip_address)
    device = _clean_device_id(device_id)

    # 不正の疑い: 持ち主が使っているIPからの登録(自己紹介)、同じIP・端末からの短時間の大量登録。
    # 疑いがあっても登録数には数える(管理画面で確認できるよう)が、特典は付けない。
    flag = None
    if referral.get("owner_email") and owner_logged_in_from_ip(referral["owner_email"], ip_address):
        flag = "owner_ip"
    elif ip_hash and count_recent_referrals(ip_hash=ip_hash) >= REFERRAL_BURST_LIMIT:
        flag = "ip_burst"
    elif device and count_recent_referrals(device_id=device) >= REFERRAL_BURST_LIMIT:
        flag = "device_burst"

    if not attach_referral(user_id, referral["code"], ip_hash, device, flag):
        raise HTTPException(status_code=409, detail="招待コードは、すでに登録済みです(1人1回まで)。")

    result = {"code": referral["code"], "reward_plan": None, "reward_until": None}
    is_ios = (platform or "").lower() == "ios"
    if flag:
        logger.warning("招待コードの登録を要注意として記録しました: code=%s flag=%s", referral["code"], flag)
    elif referral.get("reward_plan") in REFERRAL_REWARD_PLANS and referral.get("reward_days", 0) > 0 and (
        REFERRAL_IN_IOS_APP or not is_ios
    ):
        until = (datetime.now(timezone.utc) + timedelta(days=int(referral["reward_days"]))).isoformat()
        grant_trial(user_id, referral["reward_plan"], until)
        result.update(reward_plan=referral["reward_plan"], reward_until=until)
    return result


class ReferralClickRequest(BaseModel):
    code: str = Field(max_length=64)
    device_id: Optional[str] = Field(default=None, max_length=64)


class ReferralApplyRequest(BaseModel):
    code: str = Field(max_length=64)
    device_id: Optional[str] = Field(default=None, max_length=64)
    platform: Optional[str] = Field(default=None, max_length=16)


class ReferralCreateRequest(BaseModel):
    code: str = Field(max_length=64)
    influencer_name: str = Field(min_length=1, max_length=100)
    owner_email: Optional[str] = Field(default=None, max_length=254)
    reward_plan: Optional[str] = Field(default=None, max_length=16)
    reward_days: int = Field(default=0, ge=0, le=365)
    expires_at: Optional[str] = Field(default=None, max_length=40)


def _enforce_referral_ip_rate_limit(request: Request) -> None:
    ip_address = _client_ip(request)
    if ip_address:
        _enforce_rate_limit(
            "referral-ip", ip_address, REFERRAL_IP_RATE_LIMIT_PER_MINUTE, "リクエストが多すぎます。しばらく待って再試行してください。"
        )


@app.get("/referral/config")
def referral_config():
    """画面側で、iPhoneアプリに招待コード欄を出すかどうかを決めるための設定。"""
    return {"ios_enabled": REFERRAL_IN_IOS_APP}


@app.post("/referral/click")
def referral_click(payload: ReferralClickRequest, request: Request):
    """?ref=CODE 付きのリンクが開かれたことを記録する(ログイン不要)。使えないコードは記録しない。"""
    _enforce_referral_ip_rate_limit(request)
    try:
        record = _validate_referral_code(payload.code)
    except HTTPException as exc:
        return {"valid": False, "detail": exc.detail}
    record_referral_click(record["code"], _referral_ip_hash(_client_ip(request)), _clean_device_id(payload.device_id))
    return {"valid": True, "code": record["code"]}


@app.get("/referral/validate")
def referral_validate(code: str, request: Request):
    """新規登録画面で、入力された招待コードが使えるかと、特典の内容を返す(ログイン不要)。"""
    _enforce_referral_ip_rate_limit(request)
    record = _validate_referral_code(code)
    return {"code": record["code"], "reward_plan": record["reward_plan"], "reward_days": record["reward_days"]}


@app.post("/referral/apply")
def referral_apply(payload: ReferralApplyRequest, request: Request, user_id: str = Depends(get_current_user)):
    """Apple/Google/GitHub/Microsoftで登録した直後に、保存しておいた招待コードを紐づける。"""
    _enforce_referral_ip_rate_limit(request)
    user = get_user_referral(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")
    if user_id.startswith("guest:"):
        raise HTTPException(status_code=403, detail="招待コードは、登録したアカウントで使えます。")
    if user["referral_code"]:
        raise HTTPException(status_code=409, detail="招待コードは、すでに登録済みです(1人1回まで)。")
    created = datetime.fromisoformat(user["created_at"])
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) - created > timedelta(hours=REFERRAL_APPLY_WINDOW_HOURS):
        raise HTTPException(status_code=403, detail="招待コードは、新規登録したときにだけ使えます。")
    referral = _validate_referral_code(payload.code)
    return _apply_referral(user_id, user["email"], referral, request, payload.device_id, payload.platform)


@app.get("/admin/referrals")
def admin_referrals(_admin_user_id: str = Depends(require_admin)):
    return {"items": referral_stats()}


@app.post("/admin/referrals", status_code=201)
def admin_referrals_create(payload: ReferralCreateRequest, _admin_user_id: str = Depends(require_admin)):
    code = normalize_referral_code(payload.code)
    if not REFERRAL_CODE_PATTERN.match(code):
        raise HTTPException(status_code=400, detail="コードは英数字・ハイフン・アンダースコアの3〜32文字にしてください。")
    if payload.reward_plan and payload.reward_plan not in REFERRAL_REWARD_PLANS:
        raise HTTPException(status_code=400, detail="特典のプランは pro か max を指定してください。")
    if bool(payload.reward_plan) != bool(payload.reward_days):
        raise HTTPException(status_code=400, detail="特典を付ける場合は、プランと日数の両方を指定してください。")
    expires_at = None
    if payload.expires_at:
        try:
            expires = datetime.fromisoformat(payload.expires_at)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="有効期限の形式が正しくありません(例: 2027-03-31)。") from exc
        if expires.tzinfo is None:
            # 日付だけの指定は、その日の終わり(日本時間)まで有効にする
            if len(payload.expires_at.strip()) <= 10:
                expires = expires + timedelta(days=1)
            expires = expires.replace(tzinfo=timezone(timedelta(hours=9)))
        expires_at = expires.astimezone(timezone.utc).isoformat()
    owner_email = (payload.owner_email or "").strip().lower() or None
    if not create_referral_code(code, payload.influencer_name.strip(), owner_email, payload.reward_plan, payload.reward_days, expires_at):
        raise HTTPException(status_code=409, detail="同じコードがすでにあります。")
    return get_referral_code(code)


@app.post("/admin/referrals/{code}/disable")
def admin_referrals_disable(code: str, _admin_user_id: str = Depends(require_admin)):
    if not set_referral_code_disabled(normalize_referral_code(code), True):
        raise HTTPException(status_code=404, detail="コードが見つかりません")
    return get_referral_code(normalize_referral_code(code))


@app.post("/admin/referrals/{code}/enable")
def admin_referrals_enable(code: str, _admin_user_id: str = Depends(require_admin)):
    if not set_referral_code_disabled(normalize_referral_code(code), False):
        raise HTTPException(status_code=404, detail="コードが見つかりません")
    return get_referral_code(normalize_referral_code(code))


@app.get("/admin/referrals.csv")
def admin_referrals_csv(_admin_user_id: str = Depends(require_admin)):
    """コードごとの集計をCSVで返す(Excelで文字化けしないよう、先頭にBOMを付ける)。"""
    import csv

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["code", "influencer_name", "owner_email", "reward_plan", "reward_days", "expires_at", "disabled_at",
         "clicks", "signups", "flagged_signups", "paid_conversions", "conversion_rate", "revenue"]
    )
    for item in referral_stats():
        rate = f"{item['conversions'] / item['signups']:.1%}" if item["signups"] else ""
        revenue = " / ".join(f"{cur} {amount:g}" for cur, amount in sorted(item["revenue"].items()))
        writer.writerow(
            [item["code"], item["influencer_name"], item["owner_email"] or "", item["reward_plan"] or "",
             item["reward_days"], item["expires_at"] or "", item["disabled_at"] or "",
             item["clicks"], item["signups"], item["flagged_signups"], item["conversions"], rate, revenue]
        )
    return PlainResponse(
        content="﻿" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="referrals.csv"'},
    )


# 小数点のない通貨(Stripeの金額が最小単位=そのままの額で届く)
_ZERO_DECIMAL_CURRENCIES = {"jpy", "krw", "vnd", "clp", "pyg", "xof", "xaf", "ugx", "rwf", "kmf", "gnf", "djf", "bif", "mga", "vuv", "xpf"}


def _record_stripe_referral_payment(event: Any, data: dict) -> None:
    """Stripeの支払い完了(invoice.paid)を、招待経由のユーザーなら有料転換・売上として記録する。"""
    customer_id = data.get("customer")
    user_id = get_user_id_by_stripe_customer(customer_id) if customer_id else None
    amount_paid = data.get("amount_paid") or 0
    if not user_id or amount_paid <= 0:
        return
    currency = (data.get("currency") or "").lower()
    amount = amount_paid if currency in _ZERO_DECIMAL_CURRENCIES else amount_paid / 100
    source = "stripe" if event.get("livemode") else "stripe_test"
    plan = get_or_create_entitlement(user_id).get("plan")
    record_referral_payment(f"stripe:{data.get('id') or event.get('id')}", user_id, source, plan, amount, currency)


@app.post("/billing/checkout")
def billing_checkout(payload: CheckoutRequest, user_id: str = Depends(get_current_user)):
    """指定プランへのアップグレード用に、Stripe Checkoutのセッションを作成してURLを返す。"""
    if not stripe.api_key:
        raise HTTPException(status_code=503, detail="決済機能はまだ設定されていません(STRIPE_SECRET_KEY未設定)")

    price_id = STRIPE_PLAN_PRICE_IDS.get(payload.plan)
    if not price_id:
        raise HTTPException(status_code=400, detail=f"unknown or unconfigured plan: {payload.plan}")

    entitlement = get_or_create_entitlement(user_id)
    # 既にStripeで契約中(例: Pro)なら、新しい契約を作ると二重課金になるため、今の契約の
    # 料金プランを差し替える(差額は日割りで、すぐに請求する)。プランはWebhookで反映される。
    customer_id = entitlement.get("stripe_customer_id")
    if customer_id and entitlement.get("plan_source") == "stripe":
        try:
            subscriptions = stripe.Subscription.list(customer=customer_id, status="active", limit=1)
            current = subscriptions.data[0] if subscriptions.data else None
            if current:
                item = current["items"]["data"][0]
                if item["price"]["id"] != price_id:
                    stripe.Subscription.modify(
                        current["id"],
                        items=[{"id": item["id"], "price": price_id}],
                        proration_behavior="always_invoice",
                    )
                return {"changed": True}
        except stripe.error.StripeError as exc:
            raise HTTPException(status_code=502, detail=f"Stripeでのプラン変更に失敗しました: {exc}") from exc

    session_params = {
        "mode": "subscription",
        "line_items": [{"price": price_id, "quantity": 1}],
        "success_url": f"{FRONTEND_ORIGIN}/?checkout=success",
        "cancel_url": f"{FRONTEND_ORIGIN}/?checkout=cancel",
        "client_reference_id": user_id,
    }
    if customer_id:
        session_params["customer"] = customer_id

    try:
        session = stripe.checkout.Session.create(**session_params)
    except stripe.error.StripeError as exc:
        raise HTTPException(status_code=502, detail=f"Stripeでの決済セッション作成に失敗しました: {exc}") from exc

    return {"checkout_url": session.url}


@app.post("/billing/portal")
def billing_portal(user_id: str = Depends(get_current_user)):
    """既存の契約を管理・解約するためのStripeカスタマーポータルのURLを返す。"""
    if not stripe.api_key:
        raise HTTPException(status_code=503, detail="決済機能はまだ設定されていません(STRIPE_SECRET_KEY未設定)")

    entitlement = get_or_create_entitlement(user_id)
    customer_id = entitlement.get("stripe_customer_id")
    if not customer_id:
        raise HTTPException(status_code=400, detail="まだ決済履歴がありません")

    try:
        session = stripe.billing_portal.Session.create(customer=customer_id, return_url=FRONTEND_ORIGIN)
    except stripe.error.StripeError as exc:
        raise HTTPException(status_code=502, detail=f"Stripeカスタマーポータルの作成に失敗しました: {exc}") from exc

    return {"portal_url": session.url}


@app.post("/billing/webhook")
async def billing_webhook(request: Request):
    """Stripeからのイベント通知を受け取り、プラン変更をentitlementsに反映する。

    このエンドポイントだけは(Stripeから直接叩かれるため)get_current_userを使わず、
    代わりにStripeの署名検証(STRIPE_WEBHOOK_SECRET)で真正性を確認する。
    """
    if not STRIPE_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Webhookはまだ設定されていません(STRIPE_WEBHOOK_SECRET未設定)")

    payload = await request.body()
    signature = request.headers.get("stripe-signature", "")
    try:
        event = stripe.Webhook.construct_event(payload, signature, STRIPE_WEBHOOK_SECRET)
    except (ValueError, stripe.error.SignatureVerificationError) as exc:
        raise HTTPException(status_code=400, detail=f"invalid webhook payload: {exc}") from exc

    event_type = event["type"]
    data = event["data"]["object"]

    if event_type == "checkout.session.completed":
        user_id = data.get("client_reference_id")
        customer_id = data.get("customer")
        if user_id and customer_id:
            set_stripe_customer(user_id, customer_id)

    elif event_type in ("customer.subscription.created", "customer.subscription.updated"):
        customer_id = data.get("customer")
        items = data.get("items", {}).get("data", [])
        price_id = items[0]["price"]["id"] if items else None
        plan = STRIPE_PRICE_ID_TO_PLAN.get(price_id)
        user_id = get_user_id_by_stripe_customer(customer_id) if customer_id else None
        # サブスクが有効なステータスでなければ(未払い等)課金プランとして扱わない
        if user_id and plan and data.get("status") in ("active", "trialing"):
            set_plan(user_id, plan, "stripe")

    elif event_type in ("invoice.paid", "invoice.payment_succeeded"):
        _record_stripe_referral_payment(event, data)

    elif event_type == "customer.subscription.deleted":
        customer_id = data.get("customer")
        user_id = get_user_id_by_stripe_customer(customer_id) if customer_id else None
        # Apple(アプリ内課金)で契約中のユーザーは、Stripe側の解約でfreeに戻さない
        if user_id and get_or_create_entitlement(user_id).get("plan_source") != "apple":
            set_plan(user_id, "free")

    return {"status": "ok"}


# --- Apple アプリ内課金(RevenueCat経由) ---
# iOSアプリ内のサブスク購入はAppleのアプリ内課金で行い(Stripeの決済ページへは誘導しない)、
# RevenueCatがレシートを検証してこのWebhookに通知する。app_user_idにはこのアプリのuser_idを使う。
REVENUECAT_WEBHOOK_AUTH = os.getenv("REVENUECAT_WEBHOOK_AUTH", "").strip()
# 購入直後にサーバーからRevenueCatへ契約状況を問い合わせるためのキー(Webhookの到着を待たずに
# プランを反映する)。読み取り専用のiOS公開SDKキー(アプリに埋め込む値と同じ)で足りるため、
# 専用の値が無ければVITE_REVENUECAT_IOS_API_KEYを使う。
REVENUECAT_API_KEY = (
    os.getenv("REVENUECAT_API_KEY", "").strip() or os.getenv("VITE_REVENUECAT_IOS_API_KEY", "").strip()
)
REVENUECAT_API_URL = "https://api.revenuecat.com/v1/subscribers/"
# App Store Connectで作る商品ID→プラン。環境変数で上書きできる(形式: 商品ID:プラン,商品ID:プラン)。
_DEFAULT_REVENUECAT_PRODUCT_PLANS = {
    "com.thynora.app.pro.monthly": "pro",
    "com.thynora.app.max.monthly": "max",
}


def _load_revenuecat_product_plans() -> Dict[str, str]:
    raw = os.getenv("REVENUECAT_PRODUCT_PLANS", "").strip()
    if not raw:
        return dict(_DEFAULT_REVENUECAT_PRODUCT_PLANS)
    mapping = {}
    for pair in raw.split(","):
        product_id, _, plan = pair.partition(":")
        if product_id.strip() and plan.strip() in PLAN_TOKEN_QUOTAS:
            mapping[product_id.strip()] = plan.strip()
    return mapping


REVENUECAT_PRODUCT_PLANS = _load_revenuecat_product_plans()
_REVENUECAT_GRANT_EVENTS = {"INITIAL_PURCHASE", "RENEWAL", "PRODUCT_CHANGE", "UNCANCELLATION", "NON_RENEWING_PURCHASE"}


@app.post("/billing/revenuecat/webhook")
async def revenuecat_webhook(request: Request):
    """RevenueCatからの購入・更新・失効の通知を受け取り、プランをentitlementsに反映する。

    認証はRevenueCatのWebhook設定で指定するAuthorizationヘッダー値(REVENUECAT_WEBHOOK_AUTH)で行う。
    """
    if not REVENUECAT_WEBHOOK_AUTH:
        raise HTTPException(status_code=503, detail="Webhookはまだ設定されていません(REVENUECAT_WEBHOOK_AUTH未設定)")
    if not hmac.compare_digest(request.headers.get("authorization", ""), REVENUECAT_WEBHOOK_AUTH):
        raise HTTPException(status_code=401, detail="invalid webhook authorization")

    try:
        body = await request.json()
        event = body["event"]
        event_type = event["type"]
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="invalid webhook payload") from exc

    user_id = event.get("app_user_id")
    if not user_id or not user_exists(user_id):
        # 未知のユーザー(匿名IDなど)は無視する。再送を止めるため200で返す。
        # プランが反映されない原因を調べられるよう、種類とIDの先頭だけをログに残す。
        logger.warning("RevenueCat webhook ignored: type=%s user=%s…", event_type, str(user_id)[:12])
        return {"status": "ignored"}

    if event_type in _REVENUECAT_GRANT_EVENTS:
        # PRODUCT_CHANGE(ProからMaxへの変更など)は、変更後の商品がnew_product_idに入る
        product_id = event.get("new_product_id") or event.get("product_id")
        plan = REVENUECAT_PRODUCT_PLANS.get(product_id)
        if plan:
            set_plan(user_id, plan, "apple")
        logger.warning("RevenueCat webhook: type=%s product=%s plan=%s", event_type, product_id, plan)
        # 招待経由のユーザーなら、有料転換・売上として記録する(サンドボックスの購入は集計から除く)
        price = event.get("price_in_purchased_currency")
        if event.get("id") and isinstance(price, (int, float)) and price > 0:
            source = "apple_sandbox" if str(event.get("environment", "")).upper() == "SANDBOX" else "apple"
            record_referral_payment(f"revenuecat:{event['id']}", user_id, source, plan, float(price), event.get("currency"))
    elif event_type == "EXPIRATION":
        # Appleでの契約が切れた時だけfreeに戻す(Stripe契約を巻き込まない)
        if get_or_create_entitlement(user_id).get("plan_source") == "apple":
            set_plan(user_id, "free")

    return {"status": "ok"}


def _active_revenuecat_plan(subscriber: dict) -> Optional[str]:
    """RevenueCatの契約情報から、いま有効な一番上のプランを返す(無ければNone)。"""
    now = datetime.now(timezone.utc)
    best = None
    for product_id, sub in (subscriber.get("subscriptions") or {}).items():
        plan = REVENUECAT_PRODUCT_PLANS.get(product_id)
        expires = sub.get("expires_date")
        if not plan or not expires or sub.get("refunded_at"):
            continue
        if datetime.fromisoformat(expires.replace("Z", "+00:00")) <= now:
            continue
        if best is None or PLAN_TOKEN_QUOTAS[plan] > PLAN_TOKEN_QUOTAS[best]:
            best = plan
    return best


@app.post("/billing/revenuecat/sync")
def revenuecat_sync(user_id: str = Depends(get_current_user)):
    """購入・復元の直後にアプリから呼ぶ。RevenueCatに契約状況を問い合わせてプランを反映する。

    Webhookが遅れたり届かなかったりしても、購入した本人の画面ですぐにプランが変わるようにする。
    プランの根拠はRevenueCat(Appleのレシート検証済み)の情報だけで、アプリからの申告は信用しない。
    """
    if not REVENUECAT_API_KEY:
        raise HTTPException(status_code=503, detail="RevenueCatのAPIキーが設定されていません")
    try:
        resp = requests.get(
            REVENUECAT_API_URL + quote(user_id, safe=""),
            headers={"Authorization": f"Bearer {REVENUECAT_API_KEY}", "X-Platform": "ios"},
            timeout=15,
        )
        resp.raise_for_status()
        subscriber = resp.json().get("subscriber") or {}
    except (requests.RequestException, ValueError) as exc:
        logger.warning("RevenueCat sync failed: %s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="購入情報を確認できませんでした。時間をおいて再度お試しください") from exc

    plan = _active_revenuecat_plan(subscriber)
    current = get_or_create_entitlement(user_id)
    if plan:
        set_plan(user_id, plan, "apple")
    elif current.get("plan_source") == "apple" and current.get("plan") != "free":
        # Appleの契約が切れている(Stripeの契約は巻き込まない)
        set_plan(user_id, "free")
    logger.warning("RevenueCat sync: user=%s… plan=%s", user_id[:12], plan)
    return {"plan": plan or get_or_create_entitlement(user_id)["plan"]}


@app.get("/sessions")
def sessions(user_id: str = Depends(get_current_user)):
    return {"items": list_sessions(user_id)}


@app.post("/sessions")
def sessions_create(payload: SessionCreate, user_id: str = Depends(get_current_user)):
    return create_session(user_id, payload.title)


@app.put("/sessions/{session_id}")
def sessions_update(session_id: int, payload: SessionUpdate, user_id: str = Depends(get_current_user)):
    if not update_session(user_id, session_id, payload.title, payload.messages):
        raise HTTPException(status_code=404, detail="session not found")
    return {"status": "ok"}


@app.delete("/sessions/{session_id}")
def sessions_delete(session_id: int, user_id: str = Depends(get_current_user)):
    if not delete_session(user_id, session_id):
        raise HTTPException(status_code=404, detail="session not found")
    return {"status": "deleted"}


# `cd frontend && npm run build` 済みなら、Viteの開発用プロキシ(devサーバー限定)なしでも
# バックエンドと同一オリジンで配信できるように静的ファイルとしてマウントする。
# ビルドしていない開発時はこのディレクトリが存在しないため何もしない(devサーバー+プロキシ運用のまま)。
_FRONTEND_DIST_DIR = os.path.join(os.path.dirname(__file__), "frontend", "dist")
@app.get("/legal/terms", include_in_schema=False)
def legal_terms():
    with open(os.path.join(os.path.dirname(__file__), "TERMS.md"), encoding="utf-8") as f:
        return HTMLResponse(markdown_to_html(f.read()))


if os.path.isdir(_FRONTEND_DIST_DIR):
    app.mount("/", StaticFiles(directory=_FRONTEND_DIST_DIR, html=True), name="frontend")


if __name__ == '__main__':
    import ssl

    import uvicorn

    desktop_mode = os.getenv("DESKTOP_MODE", "").strip().lower() in {"1", "true", "yes"}
    # デスクトップ版はローカルのElectronだけから叩ければよいので127.0.0.1に留める。
    # クラウド(Render等)のコンテナはホスト側から到達できるよう0.0.0.0で待ち受ける必要がある。
    host = "127.0.0.1" if desktop_mode else os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))

    # Render等のPaaSではエッジ(ロードバランサー)がTLSを終端し、コンテナへは平文HTTPで
    # 転送されるのが通常の構成であり、それ自体は脆弱性ではない(施設内のプライベート
    # ネットワークを経由する)。一方、Renderを介さずこのアプリを直接インターネットに
    # 公開する場合(自前サーバー等)に備えて、SSL_CERTFILE/SSL_KEYFILEが設定されていれば
    # uvicorn自身がTLS 1.2未満(SSLv3/TLSv1.0/TLSv1.1)を拒否するサーバーとして
    # 起動できるようにしておく(SECURITY.md「暗号化仕様」参照)。
    ssl_certfile = os.getenv("SSL_CERTFILE", "").strip() or None
    ssl_keyfile = os.getenv("SSL_KEYFILE", "").strip() or None

    if ssl_certfile:
        config = uvicorn.Config(
            "app:app", host=host, port=port, ssl_certfile=ssl_certfile, ssl_keyfile=ssl_keyfile
        )
        config.load()
        config.ssl.minimum_version = ssl.TLSVersion.TLSv1_2  # TLS 1.2未満を拒否
        uvicorn.Server(config).run()
    else:
        uvicorn.run("app:app", host=host, port=port, reload=not desktop_mode and not IS_PRODUCTION)
