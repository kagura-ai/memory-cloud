"""OAuth2 Authorization Page i18n Messages.

Issue #221: Internationalization support for OAuth authorization page.
Issue #218: Error page messages for invalid redirect_uri pre-check.
Issue #1686: Error page messages for an authorization request refused before consent.
Issue #1741: Redirect host notice and loopback-only warning on the consent page.
Issue #2155: Loopback interstitial (callback URL shown after approval).
Issue #2129: Default-context picker on the consent page (#3369: its guidance).
Issue #3412: The texts of an additional host profile, with the name it shows.
Supports English and Japanese.
"""

OAUTH_MESSAGES: dict[str, dict[str, str | dict[str, str]]] = {
    "en": {
        "title": "Authorization Request",
        "subtitle": "Allow this app to access your Kagura Memory Cloud",
        "authorize": "Authorize",
        "cancel": "Cancel",
        "signing_in_as": "Signing in as",
        "badge_text": "Secure Authorization",
        "redirect_notice": "After you approve, you will be sent to",
        "loopback_warning_title": "This sign-in goes to an app on your own computer",
        "loopback_warning_body": (
            "This sign-in is sent to an app on this computer (a localhost "
            "address or an app link), so the name of the app has not been verified. "
            "Approve only if you just started this sign-in from an app on "
            "this computer, such as a command-line tool. Otherwise, cancel."
        ),
        "default_context_label": "Default context for this app",
        "default_context_none": "No default",
        "default_context_keep": "Keep the current default",
        "default_context_hint": (
            "Tools this app calls without naming a context use this one. "
            'With "No default", the app has to name a context on every call, '
            "and a call that names none fails. "
            "The default also decides the workspace this app's connection works in. "
            "You can change it later under Integrations > Connected apps."
        ),
        # Shown while "No default" is selected and nothing was preselected (#3369).
        "default_context_recommend": (
            "Choosing a default context is recommended. "
            "Without one, a call from this app that names no context fails."
        ),
        # Past tense: no script updates it when the user picks something else.
        "default_context_preselected": (
            '"{context}" (workspace "{workspace}") was preselected: it is the '
            "only context you can use. To connect without a default, choose "
            '"No default".'
        ),
        "permissions": {
            "read": "Read your memories",
            "write": "Write new memories",
            "delete": "Delete memories",
            "manage": "Manage your memory cloud",
        },
        "error_title": "Authorization Error",
        "error_badge": "Request Blocked",
        "error_invalid_redirect_uri_heading": "This authorization request was blocked",
        "error_invalid_redirect_uri_body": (
            "Kagura Memory Cloud could not authorize this request. The "
            "redirect_uri is missing, malformed, or not registered with the "
            "OAuth client. To protect you from phishing, the consent screen "
            "was not shown."
        ),
        "error_what_to_do": (
            "If you are the OAuth client administrator, register this "
            "redirect_uri in the Kagura Memory Cloud admin panel and try "
            "again. If you arrived here from another app, ask its developer "
            "to update the redirect_uri it sends to Kagura."
        ),
        "error_redirect_uri_label": "Attempted redirect_uri",
        "error_request_heading": "This authorization request cannot be completed",
        "error_request_body": (
            "Kagura Memory Cloud cannot accept the authorization request this "
            "app sent. The consent screen was not shown and nothing was shared "
            "with the app."
        ),
        "error_consent_stale_body": (
            "This consent page can no longer be used. It was open for too long, "
            "or your sign-in or the app has changed since it was shown. Nothing "
            "was shared with the app."
        ),
        "error_request_what_to_do": (
            "Go back to the app and connect again. If this keeps happening, "
            "send the app's developer the error below."
        ),
        "error_code_label": "Error",
        "loopback_page_title": "Return to the app",
        "loopback_heading": "Return to {client}",
        "loopback_body": (
            "{client} is waiting for this sign-in. If the button does not "
            "open it, paste the URL below into {client}, on the computer "
            "where it runs."
        ),
        "loopback_continue": "Continue to {client}",
        "loopback_url_label": "Callback URL",
        "loopback_what_to_do": (
            "If the button ends on a connection error (common with WSL2, SSH or "
            "a remote machine), copy the whole URL above, or the address of the "
            "error page, and paste it where {client} asks for it. In Claude "
            "Code, the /mcp sign-in screen asks for it. The URL works once and "
            "only for a few minutes; do not share it."
        ),
    },
    "ja": {
        "title": "認可リクエスト",
        "subtitle": "このアプリがKagura Memory Cloudにアクセスすることを許可",
        "authorize": "認可",
        "cancel": "キャンセル",
        "signing_in_as": "ログイン中",
        "badge_text": "セキュア認可",
        "redirect_notice": "許可すると、次の宛先に移動します:",
        "loopback_warning_title": "このサインインはお使いのコンピューター上のアプリに送られます",
        "loopback_warning_body": (
            "このサインインはこのコンピューター上のアプリ (localhost のアドレスまたはアプリのリンク) に"
            "送られるため、アプリの名前は確認されていません。"
            "このコンピューター上のアプリ (コマンドラインツールなど) から"
            "今サインインを始めた場合にのみ許可してください。そうでなければ"
            "キャンセルしてください。"
        ),
        "default_context_label": "このアプリのデフォルトコンテキスト",
        "default_context_none": "デフォルトなし",
        "default_context_keep": "現在のデフォルトを変更しない",
        "default_context_hint": (
            "このアプリがコンテキストを指定せずに呼び出すツールは、ここで選んだ"
            "コンテキストを使います。「デフォルトなし」の場合、アプリは呼び出しのたびに"
            "コンテキストを指定する必要があり、指定のない呼び出しは失敗します。"
            "このアプリの接続が使うワークスペースも、デフォルトコンテキストで決まります。"
            "あとから「インテグレーション」の「接続済みアプリ」で変更できます。"
        ),
        "default_context_recommend": (
            "デフォルトコンテキストを選ぶことをおすすめします。選ばない場合、この"
            "アプリがコンテキストを指定せずに行う呼び出しは失敗します。"
        ),
        "default_context_preselected": (
            "利用できるコンテキストが 1 つだけのため、「{context}」 "
            "(ワークスペース「{workspace}」) をあらかじめ選択しました。"
            "デフォルトを設定せずに接続する場合は「デフォルトなし」を選んでください。"
        ),
        "permissions": {
            "read": "メモリーの読み取り",
            "write": "新しいメモリーの作成",
            "delete": "メモリーの削除",
            "manage": "メモリークラウドの管理",
        },
        "error_title": "認可エラー",
        "error_badge": "リクエストをブロックしました",
        "error_invalid_redirect_uri_heading": "この認可リクエストはブロックされました",
        "error_invalid_redirect_uri_body": (
            "Kagura Memory Cloud はこのリクエストを認可できませんでした。"
            "redirect_uri が指定されていない、形式が不正、または OAuth クライアントに"
            "登録されていません。フィッシングからユーザーを保護するため、認可画面は"
            "表示されませんでした。"
        ),
        "error_what_to_do": (
            "あなたが OAuth クライアントの管理者であれば、Kagura Memory Cloud の"
            "管理画面でこの redirect_uri を登録してから再度お試しください。"
            "別のアプリから来た場合は、そのアプリの開発者に連絡して、Kagura に送る"
            "redirect_uri を修正してもらってください。"
        ),
        "error_redirect_uri_label": "リクエストされた redirect_uri",
        "error_request_heading": "この認可リクエストは完了できません",
        "error_request_body": (
            "このアプリから送られた認可リクエストを Kagura Memory Cloud は"
            "受け付けられません。認可画面は表示されず、アプリには何も共有"
            "されていません。"
        ),
        "error_consent_stale_body": (
            "この認可画面はもう使用できません。開いたまま時間が経ちすぎたか、"
            "表示後にサインインの状態またはアプリの設定が変わりました。"
            "アプリには何も共有されていません。"
        ),
        "error_request_what_to_do": (
            "アプリに戻って、もう一度接続してください。繰り返し発生する場合は、"
            "下のエラーをアプリの開発者に伝えてください。"
        ),
        "error_code_label": "エラー",
        "loopback_page_title": "アプリに戻る",
        "loopback_heading": "{client} に戻る",
        "loopback_body": (
            "{client} がサインインを待っています。ボタンで開かない場合は、"
            "下の URL を {client} が動いているコンピューターで {client} に"
            "貼り付けてください。"
        ),
        "loopback_continue": "{client} に進む",
        "loopback_url_label": "コールバック URL",
        "loopback_what_to_do": (
            "ボタンを押して接続エラーになった場合 (WSL2、SSH、リモートマシンで"
            "よく起きます) は、上の URL 全体、またはエラーページのアドレスを"
            "コピーし、{client} が求める場所に貼り付けてください。Claude Code では"
            " /mcp のサインイン画面が URL を求めます。この URL は一度だけ、"
            "数分間しか使えません。他の人に共有しないでください。"
        ),
    },
}


def get_oauth_messages(locale: str) -> dict[str, str | dict[str, str]]:
    """Get OAuth messages for the specified locale.

    Args:
        locale: Language code (e.g., "en", "ja")

    Returns:
        Messages dictionary for the locale, falls back to English if not found
    """
    return OAUTH_MESSAGES.get(locale, OAUTH_MESSAGES["en"])


# The texts that name the service or its administration, for the pages of an additional
# host profile. ``{service}`` is the name the profile shows.
_PROFILE_MESSAGES: dict[str, dict[str, str]] = {
    "en": {
        "subtitle": "Allow this app to access your {service}",
        "permission_manage": "Manage your memories",
        "error_invalid_redirect_uri_body": (
            "{service} could not authorize this request. The redirect_uri is missing, "
            "malformed, or not registered for this app. To protect you from phishing, the "
            "consent screen was not shown."
        ),
        "error_what_to_do": (
            "Go back to the app and connect again. If this keeps happening, ask the app's "
            "developer to check the redirect_uri it sends."
        ),
        "error_request_body": (
            "{service} cannot accept the authorization request this app sent. The consent "
            "screen was not shown and nothing was shared with the app."
        ),
        "access_refused_heading": "This account cannot be used here",
        "access_refused_body": (
            "The account you are signed in with cannot use {service}. Nothing was shared "
            "with the app."
        ),
        "access_unavailable_heading": "Please try again",
        "access_unavailable_body": (
            "{service} could not check your account just now. Nothing was shared with the "
            "app. Reload this page in a moment."
        ),
        "access_busy_heading": "Too many requests",
        "access_busy_body": (
            "{service} received too many requests from your account in a short time. Nothing "
            "was shared with the app. Wait a minute, then reload this page."
        ),
        "access_second_factor_heading": "Set up a second factor",
        "access_second_factor_body": (
            "{service} requires a second sign-in factor, such as an authenticator app, and "
            "your account has none. It cannot be set up on this page. Nothing was shared "
            "with the app. Once your account has a second factor, sign in again and connect "
            "from the app once more."
        ),
    },
    "ja": {
        "subtitle": "このアプリが {service} にアクセスすることを許可",
        "permission_manage": "メモリーの管理",
        "error_invalid_redirect_uri_body": (
            "{service} はこのリクエストを認可できませんでした。"
            "redirect_uri が指定されていない、形式が不正、またはこのアプリに"
            "登録されていません。フィッシングからユーザーを保護するため、認可画面は"
            "表示されませんでした。"
        ),
        "error_what_to_do": (
            "アプリに戻って、もう一度接続してください。繰り返し発生する場合は、"
            "アプリの開発者に、送信している redirect_uri の確認を依頼してください。"
        ),
        "error_request_body": (
            "このアプリから送られた認可リクエストを {service} は受け付けられません。"
            "認可画面は表示されず、アプリには何も共有されていません。"
        ),
        "access_refused_heading": "このアカウントはここでは使えません",
        "access_refused_body": (
            "サインイン中のアカウントでは {service} を利用できません。"
            "アプリには何も共有されていません。"
        ),
        "access_unavailable_heading": "もう一度お試しください",
        "access_unavailable_body": (
            "{service} は現在アカウントを確認できません。アプリには何も共有されていません。"
            "しばらくしてからこのページを再読み込みしてください。"
        ),
        "access_busy_heading": "リクエストが多すぎます",
        "access_busy_body": (
            "短い時間に、このアカウントから {service} へのリクエストが多すぎました。"
            "アプリには何も共有されていません。"
            "1 分ほど待ってから、このページを再読み込みしてください。"
        ),
        "access_second_factor_heading": "2 段階認証の設定が必要です",
        "access_second_factor_body": (
            "{service} の利用には、認証アプリなどの 2 段階認証が必要ですが、"
            "このアカウントにはまだ設定されていません。このページでは設定できません。"
            "アプリには何も共有されていません。"
            "2 段階認証を設定した後、もう一度サインインし、アプリから接続し直してください。"
        ),
    },
}


def get_profile_oauth_messages(locale: str, service: str) -> dict[str, str | dict[str, str]]:
    """Get the OAuth messages of an additional host profile (#3412).

    Args:
        locale: Language code (e.g., "en", "ja"); another one falls back to English.
        service: The name the profile shows, put in as it is.

    Returns:
        A new dictionary: the messages of the locale with those of the profile in place.
    """
    own = {
        # Not ``format``: a name may hold braces.
        key: text.replace("{service}", service)
        for key, text in _PROFILE_MESSAGES.get(locale, _PROFILE_MESSAGES["en"]).items()
    }
    messages = {**get_oauth_messages(locale), **own}
    permissions = messages["permissions"]
    assert isinstance(permissions, dict)
    messages["permissions"] = {**permissions, "manage": own["permission_manage"]}
    return messages
