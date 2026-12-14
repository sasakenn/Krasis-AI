import { render, screen, fireEvent, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App, { getMicrosoftRedirectUri } from './App.jsx'
import { LanguageProvider } from './i18n.jsx'

// テストは既定言語(日本語)の文言を前提にしているため、LanguageProviderでラップして描画する。
function renderApp() {
  return render(
    <LanguageProvider>
      <App />
    </LanguageProvider>
  )
}

const LENGTH_QUESTION_RESPONSE = {
  type: 'length_question',
  message: '生成する分量の目安を選んでください。',
  options: [
    { key: '1-100', label: '1〜100文字' },
    { key: '101-1000', label: '101〜1000文字' },
  ],
}

const OUTLINE_RESPONSE = {
  type: 'outline',
  id: 1,
  title: 'テスト計画',
  research_question: '中心の問い',
  sections: [
    {
      heading: '背景',
      purpose: '背景を整理する',
      search_query: 'background research',
      literature: [],
    },
  ],
}

function jsonResponse(body) {
  return { ok: true, text: async () => JSON.stringify(body), json: async () => body }
}

function jsonErrorResponse(status, detail) {
  return { ok: false, status, text: async () => JSON.stringify({ detail }) }
}

// /sessions への GET/POST/PUT/DELETE をインメモリで模倣する簡易フェイクバックエンド。
function createFakeSessionsBackend(initialSessions = []) {
  let nextId = initialSessions.reduce((max, s) => Math.max(max, s.id), 0) + 1
  const store = new Map(initialSessions.map((s) => [s.id, { ...s }]))

  return {
    store,
    handle(url, options = {}) {
      const method = options.method || 'GET'

      if (url === '/sessions' && method === 'GET') {
        return Promise.resolve(jsonResponse({ items: Array.from(store.values()) }))
      }
      if (url === '/sessions' && method === 'POST') {
        const body = JSON.parse(options.body)
        const session = { id: nextId++, title: body.title, messages: [] }
        store.set(session.id, session)
        return Promise.resolve(jsonResponse(session))
      }

      const match = url.match(/^\/sessions\/(\d+)$/)
      if (match && method === 'PUT') {
        const id = Number(match[1])
        const body = JSON.parse(options.body)
        store.set(id, { id, title: body.title, messages: body.messages })
        return Promise.resolve(jsonResponse({ status: 'ok' }))
      }
      if (match && method === 'DELETE') {
        store.delete(Number(match[1]))
        return Promise.resolve(jsonResponse({ status: 'deleted' }))
      }

      return null
    },
  }
}

const DEFAULT_USAGE = {
  user_id: 'test-user',
  plan: 'free',
  tokens_used: 100,
  tokens_quota: 20000,
  period_start: '2026-01-01T00:00:00+00:00',
  current_terms_version: '2026-11-08',
  terms_version: '2026-11-08',
  terms_accepted_at: '2026-11-08T00:00:00+00:00',
}

// /tasks への GET/POST/PUT/DELETE をインメモリで模倣する簡易フェイクバックエンド。
function createFakeTasksBackend(initialTasks = []) {
  let nextId = initialTasks.reduce((max, t) => Math.max(max, t.id), 0) + 1
  const store = new Map(initialTasks.map((t) => [t.id, { ...t }]))

  return {
    store,
    handle(url, options = {}) {
      const method = options.method || 'GET'

      if (url === '/tasks' && method === 'GET') {
        return Promise.resolve(jsonResponse({ items: Array.from(store.values()) }))
      }
      if (url === '/tasks' && method === 'POST') {
        const body = JSON.parse(options.body)
        const now = new Date()
        const estimatedMinutes = 45
        const remindAt = new Date(now.getTime() + estimatedMinutes * 60000).toISOString()
        const task = {
          id: nextId++,
          description: body.description,
          deadline: body.deadline || null,
          estimated_minutes: estimatedMinutes,
          remind_at: remindAt,
          reasoning: 'テスト用の固定見積もりです。',
          status: 'pending',
          reminded_at: null,
          created_at: now.toISOString(),
        }
        store.set(task.id, task)
        return Promise.resolve(jsonResponse(task))
      }

      const statusMatch = url.match(/^\/tasks\/(\d+)\/status$/)
      if (statusMatch && method === 'PUT') {
        const id = Number(statusMatch[1])
        const body = JSON.parse(options.body)
        const task = store.get(id)
        if (task) task.status = body.status
        return Promise.resolve(jsonResponse({ status: 'ok' }))
      }

      const deleteMatch = url.match(/^\/tasks\/(\d+)$/)
      if (deleteMatch && method === 'DELETE') {
        store.delete(Number(deleteMatch[1]))
        return Promise.resolve(jsonResponse({ status: 'deleted' }))
      }

      return null
    },
  }
}

const MFA_TEST_CODE = '123456'

function mockFetch({
  history = { items: [] },
  generateResponses = [],
  sessions = [],
  tasks = [],
  usage = DEFAULT_USAGE,
  mfaRequiredOnLogin = false,
  mfaInitialState = { enabled: false, pending: false },
  securityEvents = [],
} = {}) {
  let call = 0
  let acceptedTermsVersion = usage.terms_version
  let historyItems = history.items.map((item) => ({ is_private: false, ...item }))
  const sessionsBackend = createFakeSessionsBackend(sessions)
  const tasksBackend = createFakeTasksBackend(tasks)
  const mfaState = { ...mfaInitialState }

  global.fetch = vi.fn((url, options = {}) => {
    const method = options.method || 'GET'

    if (url === '/me' && method === 'GET') {
      return Promise.resolve(jsonResponse({ ...usage, terms_version: acceptedTermsVersion }))
    }

    if (url === '/me/terms-acceptance' && method === 'POST') {
      acceptedTermsVersion = JSON.parse(options.body).version
      return Promise.resolve(jsonResponse({ terms_version: acceptedTermsVersion, accepted_at: '2026-11-08T00:00:00+00:00' }))
    }

    if (url === '/activity/ping' && method === 'POST') {
      return Promise.resolve(jsonResponse({ status: 'ok' }))
    }

    if (typeof url === 'string' && url.startsWith('/activity/summary')) {
      return Promise.resolve(jsonResponse({ items: [] }))
    }

    if (url === '/auth/dev' && method === 'POST') {
      return Promise.resolve(jsonResponse({ token: 'dev-token' }))
    }

    if (url === '/auth/code/signup' && method === 'POST') {
      // サインアップ単体ではトークンを発行しない(コードの持ち主であることを
      // 確認する前にログインさせない仕様)。届いたコードは/auth/code/loginで検証する。
      return Promise.resolve(jsonResponse({ message: 'ログインコードをメールで送信しました。届いたコードでログインしてください。' }))
    }

    if (url === '/auth/code/login' && method === 'POST') {
      if (mfaRequiredOnLogin) {
        return Promise.resolve(jsonResponse({ mfa_required: true, mfa_token: 'pretend-mfa-token' }))
      }
      return Promise.resolve(jsonResponse({ token: 'code-login-token' }))
    }

    if (url === '/auth/mfa/verify' && method === 'POST') {
      const body = JSON.parse(options.body)
      if (body.mfa_token === 'pretend-mfa-token' && body.code === MFA_TEST_CODE) {
        return Promise.resolve(jsonResponse({ token: 'mfa-verified-token' }))
      }
      return Promise.resolve(jsonErrorResponse(401, '認証アプリのコードが正しくありません'))
    }

    if (url === '/auth/mfa/status' && method === 'GET') {
      return Promise.resolve(jsonResponse({ ...mfaState }))
    }

    if (url === '/auth/mfa/setup' && method === 'POST') {
      mfaState.pending = true
      return Promise.resolve(
        jsonResponse({ secret: 'ABCDEFGHIJKLMNOP', otpauth_url: 'otpauth://totp/Paper%20Assistant' })
      )
    }

    if (url === '/auth/mfa/confirm' && method === 'POST') {
      const body = JSON.parse(options.body)
      if (body.code !== MFA_TEST_CODE) {
        return Promise.resolve(jsonErrorResponse(400, '認証アプリのコードが正しくありません'))
      }
      mfaState.enabled = true
      mfaState.pending = false
      // MFA有効化は既存セッションを一括失効させ、新しいトークンを返す仕様。
      return Promise.resolve(jsonResponse({ enabled: true, token: 'token-after-mfa-enable' }))
    }

    if (url === '/auth/mfa/disable' && method === 'POST') {
      const body = JSON.parse(options.body)
      if (body.code !== MFA_TEST_CODE) {
        return Promise.resolve(jsonErrorResponse(401, '認証アプリのコードが正しくありません'))
      }
      mfaState.enabled = false
      mfaState.pending = false
      return Promise.resolve(jsonResponse({ enabled: false, token: 'token-after-mfa-disable' }))
    }

    if (url === '/auth/logout-all' && method === 'POST') {
      return Promise.resolve(jsonResponse({ token: 'token-after-logout-all' }))
    }

    if (url === '/auth/security-events' && method === 'GET') {
      return Promise.resolve(jsonResponse({ items: securityEvents }))
    }

    if (url === '/auth/code/reissue' && method === 'POST') {
      return Promise.resolve(
        jsonResponse({ message: 'このメールアドレスが登録されていれば、新しいコードを送信しました。' })
      )
    }

    if (url === '/billing/checkout' && method === 'POST') {
      return Promise.resolve(jsonResponse({ checkout_url: 'https://checkout.stripe.com/fake' }))
    }

    if (url === '/billing/portal' && method === 'POST') {
      return Promise.resolve(jsonResponse({ portal_url: 'https://billing.stripe.com/fake' }))
    }

    if (typeof url === 'string' && url.startsWith('/history')) {
      const deleteMatch = url.match(/^\/history\/(\d+)$/)
      const privacyMatch = url.match(/^\/history\/(\d+)\/private$/)

      if (privacyMatch && method === 'PUT') {
        const id = Number(privacyMatch[1])
        const body = JSON.parse(options.body)
        const item = historyItems.find((h) => h.id === id)
        if (item) item.is_private = body.is_private
        return Promise.resolve(jsonResponse({ status: 'ok' }))
      }
      if (deleteMatch && method === 'DELETE') {
        const id = Number(deleteMatch[1])
        historyItems = historyItems.filter((item) => item.id !== id)
        return Promise.resolve(jsonResponse({ status: 'deleted' }))
      }
      if (url.includes('?')) {
        const params = new URL(url, 'http://localhost').searchParams
        const q = params.get('q') || ''
        const wantsPrivate = params.get('scope') === 'private'
        const filtered = historyItems.filter(
          (item) =>
            Boolean(item.is_private) === wantsPrivate && (!q || item.title.includes(q) || item.topic.includes(q))
        )
        return Promise.resolve(jsonResponse({ items: filtered }))
      }
      return Promise.resolve(jsonResponse({ items: historyItems.filter((item) => !item.is_private) }))
    }

    if (typeof url === 'string' && url.startsWith('/sessions')) {
      const result = sessionsBackend.handle(url, options)
      if (result) return result
    }

    if (typeof url === 'string' && url.startsWith('/tasks')) {
      const result = tasksBackend.handle(url, options)
      if (result) return result
    }

    if (url === '/auth/guest' && method === 'POST') {
      return Promise.resolve(jsonResponse({ token: 'guest-token' }))
    }

    if (url === '/me' && method === 'DELETE') {
      return Promise.resolve(jsonResponse({ deleted: true }))
    }

    if (url === '/referral/apply' && method === 'POST') {
      const { code } = JSON.parse(options.body)
      return Promise.resolve(jsonResponse({ code, reward_plan: 'pro', reward_until: '2026-12-20T00:00:00+00:00' }))
    }

    if (url === '/referral/click' && method === 'POST') {
      return Promise.resolve(jsonResponse({ valid: true }))
    }

    const response = generateResponses[call]
    call += 1
    return Promise.resolve(response)
  })

  return { sessionsBackend, tasksBackend }
}

async function submitTopic(topic = '生成AIと教育') {
  const textarea = await screen.findByPlaceholderText(/生成AIが学術論文の執筆プロセスに与える影響/)
  fireEvent.change(textarea, { target: { value: topic } })
  fireEvent.click(screen.getByRole('button', { name: /送信/ }))
}

async function renderOutlineApp() {
  const rendered = renderApp()
  fireEvent.click(await screen.findByRole('button', { name: '# outline-generator' }))
  await screen.findByPlaceholderText(/生成AIが学術論文の執筆プロセスに与える影響/)
  return rendered
}

beforeEach(() => {
  localStorage.clear()
  // 大半のテストはログイン済み状態のアプリ本体を検証したいので、あらかじめトークンを
  // 入れておく(未ログイン時の挙動を見るテストは個別にトークンを消してから使う)。
  localStorage.setItem('paper-assistant-token', 'test-token')
  mockFetch()
})

describe('TermsAcceptance', () => {
  it('requires explicit acceptance before loading the app', async () => {
    mockFetch({ usage: { ...DEFAULT_USAGE, terms_version: null, terms_accepted_at: null } })
    renderApp()

    const dialog = await screen.findByRole('dialog')
    const acceptButton = within(dialog).getByRole('button', { name: '利用規約に同意して続ける' })
    expect(acceptButton).toBeDisabled()
    expect(global.fetch).not.toHaveBeenCalledWith('/sessions', expect.anything())

    fireEvent.click(within(dialog).getByRole('checkbox'))
    fireEvent.click(acceptButton)

    await waitFor(() => expect(screen.getByRole('button', { name: '# outline-generator' })).toBeInTheDocument())
    expect(global.fetch).toHaveBeenCalledWith('/me/terms-acceptance', expect.objectContaining({ method: 'POST' }))
  })
})

describe('App', () => {
  it('shows the empty-state hint when there are no messages yet', async () => {
    await renderOutlineApp()
    await waitFor(() => expect(screen.getByText(/テーマを入力し/)).toBeInTheDocument())
  })

  it('asks for a target length after the first submit, then generates an outline once chosen', async () => {
    mockFetch({ generateResponses: [jsonResponse(LENGTH_QUESTION_RESPONSE), jsonResponse(OUTLINE_RESPONSE)] })

    await renderOutlineApp()
    await submitTopic()

    await waitFor(() => expect(screen.getByText(LENGTH_QUESTION_RESPONSE.message)).toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: '1〜100文字' }))

    await waitFor(() => expect(screen.getByText('テスト計画')).toBeInTheDocument())
    expect(screen.getByText('中心の問い')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Markdownでダウンロード/ })).toBeInTheDocument()
  })

  it('shows an error message when the request fails', async () => {
    mockFetch({ generateResponses: [{ ok: false, status: 500, text: async () => 'boom' }] })

    await renderOutlineApp()
    await submitTopic()

    await waitFor(() => expect(screen.getAllByText(/Error/).length).toBeGreaterThan(0))
    expect(screen.getAllByText(/boom/).length).toBeGreaterThan(0)
  })

  it('shows the parsed detail message when the backend returns a JSON error body', async () => {
    mockFetch({
      generateResponses: [
        { ok: false, status: 400, text: async () => JSON.stringify({ detail: 'topic is required' }) },
      ],
    })

    await renderOutlineApp()
    await submitTopic()

    await waitFor(() => expect(screen.getAllByText(/topic is required/).length).toBeGreaterThan(0))
  })

  it('restores messages from the server on remount', async () => {
    mockFetch({ generateResponses: [jsonResponse(LENGTH_QUESTION_RESPONSE)] })

    const { unmount } = await renderOutlineApp()
    await submitTopic('生成AIと教育')
    await waitFor(() => expect(screen.getByText(LENGTH_QUESTION_RESPONSE.message)).toBeInTheDocument())
    unmount()

    await renderOutlineApp()
    await waitFor(() => expect(screen.getByText(LENGTH_QUESTION_RESPONSE.message)).toBeInTheDocument())
    expect(screen.getAllByText('生成AIと教育').length).toBeGreaterThan(0)
  })

  it('starts a fresh thread in a new tab, keeping the previous one reachable', async () => {
    mockFetch({ generateResponses: [jsonResponse(LENGTH_QUESTION_RESPONSE)] })
    await renderOutlineApp()
    await submitTopic('生成AIと教育')
    await waitFor(() => expect(screen.getByText(LENGTH_QUESTION_RESPONSE.message)).toBeInTheDocument())
    expect(screen.getAllByText('生成AIと教育').length).toBeGreaterThan(0)

    // 未送信の下書き(分量待ちの一時状態)が残っているので、新規スレッドの作成は確認を挟む
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    fireEvent.click(screen.getByRole('button', { name: '新規スレッド' }))

    // 新しいタブがアクティブになり、そのスレッドの中身(長さの質問)は消える
    await waitFor(() => expect(screen.queryByText(LENGTH_QUESTION_RESPONSE.message)).not.toBeInTheDocument())
    expect(screen.getByText(/下のボックスにテーマを入力し/)).toBeInTheDocument()
    // 前のタブ自体はタブバーに残り、タブ名としてテーマがまだ1箇所だけ表示される
    expect(screen.getAllByText('生成AIと教育')).toHaveLength(1)
    confirmSpy.mockRestore()
  })

  it('lists server-side history and opens an item in a new tab', async () => {
    mockFetch({
      history: {
        items: [{ id: 7, created_at: '2026-08-30T01:00:00Z', topic: '過去のテーマ', field: '一般', title: '過去の計画' }],
      },
    })

    await renderOutlineApp()
    await waitFor(() => expect(screen.getByText('過去の計画')).toBeInTheDocument())

    global.fetch.mockImplementationOnce((url) => {
      expect(url).toBe('/history/7')
      return Promise.resolve(
        jsonResponse({
          id: 7,
          topic: '過去のテーマ',
          field: '一般',
          title: '過去の計画',
          outline: OUTLINE_RESPONSE,
        })
      )
    })

    fireEvent.click(screen.getByText('過去の計画'))

    await waitFor(() => expect(screen.getAllByText('テスト計画').length).toBeGreaterThan(0))
    expect(screen.getAllByText('過去の計画').length).toBeGreaterThan(0) // タブタイトルとしても表示される
  })

  it('searches history items by query', async () => {
    mockFetch({
      history: {
        items: [
          { id: 1, created_at: '2026-08-30T01:00:00Z', topic: '生成AIと教育', field: '一般', title: '生成AI計画' },
          { id: 2, created_at: '2026-08-29T01:00:00Z', topic: '量子コンピュータ', field: '一般', title: '量子計画' },
        ],
      },
    })

    await renderOutlineApp()
    await waitFor(() => expect(screen.getByText('生成AI計画')).toBeInTheDocument())
    expect(screen.getByText('量子計画')).toBeInTheDocument()

    fireEvent.change(screen.getByPlaceholderText('履歴を検索'), { target: { value: '量子' } })

    await waitFor(() => expect(screen.queryByText('生成AI計画')).not.toBeInTheDocument())
    expect(screen.getByText('量子計画')).toBeInTheDocument()
  })

  it('deletes a history item after confirmation', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    mockFetch({
      history: {
        items: [{ id: 7, created_at: '2026-08-30T01:00:00Z', topic: '過去のテーマ', field: '一般', title: '過去の計画' }],
      },
    })

    await renderOutlineApp()
    await waitFor(() => expect(screen.getByText('過去の計画')).toBeInTheDocument())

    fireEvent.click(screen.getByTitle('この履歴を削除'))

    await waitFor(() => expect(screen.queryByText('過去の計画')).not.toBeInTheDocument())
    confirmSpy.mockRestore()
  })

  it('keeps a history item when the deletion confirmation is cancelled', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    mockFetch({
      history: {
        items: [{ id: 7, created_at: '2026-08-30T01:00:00Z', topic: '過去のテーマ', field: '一般', title: '過去の計画' }],
      },
    })

    await renderOutlineApp()
    await waitFor(() => expect(screen.getByText('過去の計画')).toBeInTheDocument())

    fireEvent.click(screen.getByTitle('この履歴を削除'))

    await waitFor(() => expect(screen.getByText('過去の計画')).toBeInTheDocument())
    confirmSpy.mockRestore()
  })

  it('sends the stored session token as a Bearer header', async () => {
    mockFetch({ generateResponses: [jsonResponse(LENGTH_QUESTION_RESPONSE)] })
    await renderOutlineApp()
    await submitTopic()

    await waitFor(() => {
      const generateCall = global.fetch.mock.calls.find(([url]) => url === '/generate')
      expect(generateCall).toBeTruthy()
      expect(generateCall[1].headers.Authorization).toBe('Bearer test-token')
    })
  })

  it('sends the private flag from the composer checkbox', async () => {
    mockFetch({ generateResponses: [jsonResponse(LENGTH_QUESTION_RESPONSE)] })
    await renderOutlineApp()

    const textarea = await screen.findByPlaceholderText(/生成AIが学術論文の執筆プロセスに与える影響/)
    fireEvent.change(textarea, { target: { value: 'シークレットテーマ' } })
    fireEvent.click(screen.getByLabelText(/シークレットとして保存/))
    fireEvent.click(screen.getByRole('button', { name: /送信/ }))

    await waitFor(() => {
      const generateCall = global.fetch.mock.calls.find(([url]) => url === '/generate')
      expect(generateCall).toBeTruthy()
      expect(generateCall[1].body.get('private')).toBe('true')
    })
  })

  it('shows the usage indicator fetched from /me', async () => {
    mockFetch({ usage: { ...DEFAULT_USAGE, plan: 'pro', tokens_used: 1234, tokens_quota: 200000 } })
    await renderOutlineApp()

    await waitFor(() => expect(screen.getByText('PRO')).toBeInTheDocument())
    expect(screen.getByText('1,234 / 200,000')).toBeInTheDocument()
  })

  it('shows upgrade buttons on the free plan and starts a Stripe checkout', async () => {
    mockFetch({ usage: { ...DEFAULT_USAGE, plan: 'free' } })
    await renderOutlineApp()

    await waitFor(() => expect(screen.getByRole('button', { name: 'Proにアップグレード' })).toBeInTheDocument())
    expect(screen.getByRole('button', { name: 'Maxにアップグレード' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '解約・プラン管理' })).not.toBeInTheDocument()
    // 購入ボタンの近くに、自動更新の説明と、利用規約・プライバシーポリシーへのリンクがある
    expect(screen.getByText(/自動更新されるサブスクリプション/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '利用規約' })).toHaveAttribute('href', expect.stringContaining('/legal/terms'))
    expect(screen.getByRole('link', { name: 'プライバシーポリシー' })).toHaveAttribute('href', 'https://krasis.xyz/legal/privacy/')

    fireEvent.click(screen.getByRole('button', { name: 'Proにアップグレード' }))

    await waitFor(() => {
      const checkoutCall = global.fetch.mock.calls.find(([url]) => url === '/billing/checkout')
      expect(checkoutCall).toBeTruthy()
      expect(JSON.parse(checkoutCall[1].body)).toEqual({ plan: 'pro' })
    })
  })

  it('shows a cancellation and billing button on a paid plan and opens the Stripe portal', async () => {
    mockFetch({ usage: { ...DEFAULT_USAGE, plan: 'pro' } })
    renderApp()

    await waitFor(() => expect(screen.getByRole('button', { name: '解約・プラン管理' })).toBeInTheDocument())
    expect(screen.queryByRole('button', { name: 'Proにアップグレード' })).not.toBeInTheDocument()
    // Proの人には、上位のMaxへ上げるボタンを出す
    expect(screen.getByRole('button', { name: 'Maxにアップグレード' })).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '解約・プラン管理' }))

    await waitFor(() => {
      const portalCall = global.fetch.mock.calls.find(([url]) => url === '/billing/portal')
      expect(portalCall).toBeTruthy()
    })
  })

  it('hides the upgrade buttons on the Max plan', async () => {
    mockFetch({ usage: { ...DEFAULT_USAGE, plan: 'max' } })
    renderApp()

    await waitFor(() => expect(screen.getByRole('button', { name: '解約・プラン管理' })).toBeInTheDocument())
    expect(screen.queryByRole('button', { name: 'Maxにアップグレード' })).not.toBeInTheDocument()
  })

  it('logs out and returns to the login screen', async () => {
    await renderOutlineApp()
    await waitFor(() => expect(screen.getByText(/テーマを入力し/)).toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: 'ログアウト' }))

    await waitFor(() => expect(screen.getByText('続けるにはログインしてください')).toBeInTheDocument())
    expect(localStorage.getItem('paper-assistant-token')).toBeNull()
  })

  it('returns to the login screen when a request comes back 401 (expired token)', async () => {
    await renderOutlineApp()
    await waitFor(() => expect(screen.getByText(/テーマを入力し/)).toBeInTheDocument())

    global.fetch = vi.fn(() => Promise.resolve(jsonErrorResponse(401, 'token expired')))
    fireEvent.click(screen.getByRole('button', { name: '新規スレッド' }))

    await waitFor(() => expect(screen.getByText('続けるにはログインしてください')).toBeInTheDocument())
    expect(localStorage.getItem('paper-assistant-token')).toBeNull()
  })

  it('toggles an individual history item between public and secret', async () => {
    mockFetch({
      history: {
        items: [
          { id: 5, created_at: '2026-08-30T01:00:00Z', topic: 'トグル対象', field: '一般', title: 'トグル計画' },
        ],
      },
    })

    await renderOutlineApp()
    await waitFor(() => expect(screen.getByText('トグル計画')).toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: 'トグル計画をシークレットにする' }))

    await waitFor(() => expect(screen.queryByText('トグル計画')).not.toBeInTheDocument())
  })

  it('shows the secret history list only when the toggle is on', async () => {
    mockFetch({
      history: {
        items: [
          { id: 1, created_at: '2026-08-30T01:00:00Z', topic: '公開テーマ', field: '一般', title: '公開計画' },
          {
            id: 2,
            created_at: '2026-08-30T01:00:00Z',
            topic: '秘密テーマ',
            field: '一般',
            title: '秘密計画',
            is_private: true,
          },
        ],
      },
    })

    const { container } = await renderOutlineApp()
    await waitFor(() => expect(screen.getByText('公開計画')).toBeInTheDocument())
    expect(screen.queryByText('秘密計画')).not.toBeInTheDocument()

    fireEvent.click(container.querySelector('.secret-toggle input'))

    await waitFor(() => expect(screen.getByText('秘密計画')).toBeInTheDocument())
    expect(screen.queryByText('公開計画')).not.toBeInTheDocument()
  })

  it('shows a dismissible error banner when sessions fail to load', async () => {
    // 401は「未認証」として専用のログイン画面への復帰処理に一本化されているので、
    // ここでは(ログインは有効なままの)サーバーエラーでバナー表示を確認する。
    global.fetch = vi.fn((url) => {
      if (url === '/me') return Promise.resolve(jsonResponse(DEFAULT_USAGE))
      if (url === '/sessions') {
        // GETもPOST(フォールバックのタブ作成)も同じ理由で失敗するケースを想定
        return Promise.resolve(jsonErrorResponse(500, 'internal server error'))
      }
      if (typeof url === 'string' && url.startsWith('/history')) {
        return Promise.resolve(jsonResponse({ items: [] }))
      }
      return Promise.resolve(jsonResponse({}))
    })

    await renderOutlineApp()

    await waitFor(() => expect(screen.getByText(/タブの読み込みに失敗しました/)).toBeInTheDocument())
    expect(screen.getByText(/internal server error/)).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'エラーを閉じる' }))
    expect(screen.queryByText(/タブの読み込みに失敗しました/)).not.toBeInTheDocument()
  })

  it('shows an error banner when deleting a history item fails', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    mockFetch({
      history: {
        items: [{ id: 7, created_at: '2026-08-30T01:00:00Z', topic: '過去のテーマ', field: '一般', title: '過去の計画' }],
      },
    })

    await renderOutlineApp()
    await waitFor(() => expect(screen.getByText('過去の計画')).toBeInTheDocument())

    global.fetch.mockImplementationOnce((url, options) => {
      expect(url).toBe('/history/7')
      expect(options.method).toBe('DELETE')
      return Promise.resolve(jsonErrorResponse(500, 'internal error'))
    })

    fireEvent.click(screen.getByTitle('この履歴を削除'))

    await waitFor(() => expect(screen.getByText(/履歴の削除に失敗しました/)).toBeInTheDocument())
    expect(screen.getByText(/internal error/)).toBeInTheDocument()
    confirmSpy.mockRestore()
  })

  it('asks for confirmation before starting a new thread with unsaved composer input', async () => {
    await renderOutlineApp()
    await waitFor(() => expect(screen.getAllByText('新規タブ').length).toBeGreaterThan(0))

    const textarea = await screen.findByPlaceholderText(/生成AIが学術論文の執筆プロセスに与える影響/)
    fireEvent.change(textarea, { target: { value: '未送信の下書き' } })

    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)

    fireEvent.click(screen.getByRole('button', { name: '新規スレッド' }))
    expect(confirmSpy).toHaveBeenCalled()
    expect(textarea).toHaveValue('未送信の下書き') // キャンセルしたのでスレッドは変わらない

    confirmSpy.mockReturnValue(true)
    fireEvent.click(screen.getByRole('button', { name: '新規スレッド' }))
    await waitFor(() => expect(screen.queryByDisplayValue('未送信の下書き')).not.toBeInTheDocument())

    confirmSpy.mockRestore()
  })
})

describe('LoginScreen', () => {
  beforeEach(() => {
    localStorage.removeItem('paper-assistant-token')
  })

  it('shows the login screen when there is no stored token', async () => {
    renderApp()
    await waitFor(() => expect(screen.getByText('続けるにはログインしてください')).toBeInTheDocument())
  })

  it('logs in via the dev login button and shows the app', async () => {
    renderApp()
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /開発用ログイン/ })).toBeInTheDocument()
    )

    fireEvent.click(screen.getByRole('button', { name: /開発用ログイン/ }))

    await waitFor(() => expect(screen.getByText('今日は何をしますか?')).toBeInTheDocument())
    expect(localStorage.getItem('paper-assistant-token')).toBe('dev-token')
  })

  it('disables provider buttons when their client id is not configured', async () => {
    renderApp()
    await waitFor(() => expect(screen.getByText('続けるにはログインしてください')).toBeInTheDocument())

    expect(screen.getByRole('button', { name: /GitHubでサインイン/ })).toBeDisabled()
  })

  it('signs up with email, then requires the emailed code before logging in', async () => {
    renderApp()
    await waitFor(() => expect(screen.getByPlaceholderText('メールアドレス')).toBeInTheDocument())

    fireEvent.change(screen.getByPlaceholderText('メールアドレス'), {
      target: { value: 'new-user@example.com' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'メールで登録してログインコードを発行' }))

    // サインアップ直後はまだログインしていない(コードの持ち主であることを
    // 確認する前にセッションを発行しない仕様)。ログインタブへ自動的に切り替わり、
    // コード入力欄が表示される。
    await waitFor(() =>
      expect(screen.getByPlaceholderText('12桁のログインコード')).toBeInTheDocument()
    )
    expect(localStorage.getItem('paper-assistant-token')).toBeNull()

    fireEvent.change(screen.getByPlaceholderText('12桁のログインコード'), {
      target: { value: 'abc123def456' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'ログインコードでログイン' }))

    await waitFor(() => expect(screen.getByText('今日は何をしますか?')).toBeInTheDocument())
    expect(localStorage.getItem('paper-assistant-token')).toBe('code-login-token')
  })

  it('logs in with an existing email and code', async () => {
    renderApp()
    await waitFor(() => expect(screen.getByRole('button', { name: 'ログイン' })).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: 'ログイン' }))

    fireEvent.change(screen.getByPlaceholderText('メールアドレス'), {
      target: { value: 'existing-user@example.com' },
    })
    fireEvent.change(screen.getByPlaceholderText('12桁のログインコード'), {
      target: { value: 'abc123def456' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'ログインコードでログイン' }))

    await waitFor(() => expect(screen.getByText('今日は何をしますか?')).toBeInTheDocument())
    expect(localStorage.getItem('paper-assistant-token')).toBe('code-login-token')
  })

  it('requests a code reissue and shows the confirmation message', async () => {
    renderApp()
    await waitFor(() => expect(screen.getByRole('button', { name: 'ログインコードを忘れた' })).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: 'ログインコードを忘れた' }))

    fireEvent.change(screen.getByPlaceholderText('メールアドレス'), {
      target: { value: 'forgot-code@example.com' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'ログインコードを再発行してメールで送る' }))

    await waitFor(() =>
      expect(screen.getByText(/このメールアドレスが登録されていれば/)).toBeInTheDocument()
    )
  })
})

describe('TaskReminders', () => {
  async function openTaskChannel() {
    renderApp()
    await waitFor(() =>
      expect(screen.getByRole('button', { name: '# task-reminders' })).toBeInTheDocument()
    )
    fireEvent.click(screen.getByRole('button', { name: '# task-reminders' }))
    await waitFor(() => expect(screen.getByText('まだタスクがありません。上のフォームから追加してください。')).toBeInTheDocument())
  }

  it('creates a task and shows the estimated time returned by the server', async () => {
    await openTaskChannel()

    fireEvent.change(screen.getByPlaceholderText(/経済学のレポート/), {
      target: { value: '統計学のレポートを書く' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'AIに見積もってもらう' }))

    await waitFor(() => expect(screen.getByText('統計学のレポートを書く')).toBeInTheDocument())
    expect(screen.getByText(/所要時間の目安: 約45分/)).toBeInTheDocument()
    expect(screen.getByText('テスト用の固定見積もりです。')).toBeInTheDocument()
  })

  it('toggles a task to done and back to pending', async () => {
    await openTaskChannel()

    fireEvent.change(screen.getByPlaceholderText(/経済学のレポート/), {
      target: { value: '完了させるタスク' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'AIに見積もってもらう' }))
    await waitFor(() => expect(screen.getByText('完了させるタスク')).toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: '完了にする' }))
    await waitFor(() => expect(screen.getByRole('button', { name: '未完了に戻す' })).toBeInTheDocument())

    const taskItem = screen.getByText('完了させるタスク').closest('li')
    expect(taskItem).toHaveClass('task-item-done')
  })

  it('deletes a task from the list', async () => {
    await openTaskChannel()

    fireEvent.change(screen.getByPlaceholderText(/経済学のレポート/), {
      target: { value: '削除するタスク' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'AIに見積もってもらう' }))
    await waitFor(() => expect(screen.getByText('削除するタスク')).toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: '🗑' }))
    await waitFor(() => expect(screen.queryByText('削除するタスク')).not.toBeInTheDocument())
  })

  it('loads existing tasks from the server on open', async () => {
    mockFetch({
      tasks: [
        {
          id: 99,
          description: '既存のタスク',
          deadline: null,
          estimated_minutes: 30,
          remind_at: new Date(Date.now() + 30 * 60000).toISOString(),
          reasoning: '',
          status: 'pending',
          reminded_at: null,
          created_at: new Date().toISOString(),
        },
      ],
    })

    renderApp()
    fireEvent.click(await screen.findByRole('button', { name: '# task-reminders' }))
    await waitFor(() => expect(screen.getByText('既存のタスク')).toBeInTheDocument())
  })
})

describe('MFA login flow', () => {
  beforeEach(() => {
    localStorage.removeItem('paper-assistant-token')
  })

  it('asks for an authenticator code when the account has MFA enabled, then logs in', async () => {
    mockFetch({ mfaRequiredOnLogin: true })
    renderApp()
    await waitFor(() => expect(screen.getByRole('button', { name: 'ログイン' })).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: 'ログイン' }))

    fireEvent.change(screen.getByPlaceholderText('メールアドレス'), {
      target: { value: 'mfa-user@example.com' },
    })
    fireEvent.change(screen.getByPlaceholderText('12桁のログインコード'), {
      target: { value: 'abc123def456' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'ログインコードでログイン' }))

    await waitFor(() =>
      expect(screen.getByText('認証アプリに表示されている6桁のコードを入力してください')).toBeInTheDocument()
    )
    expect(localStorage.getItem('paper-assistant-token')).toBeNull()

    fireEvent.change(screen.getByPlaceholderText('6桁のコード'), { target: { value: MFA_TEST_CODE } })
    fireEvent.click(screen.getByRole('button', { name: 'コードを確認してログイン' }))

    await waitFor(() => expect(screen.getByText('今日は何をしますか?')).toBeInTheDocument())
    expect(localStorage.getItem('paper-assistant-token')).toBe('mfa-verified-token')
  })

  it('shows an error and lets the user retry on a wrong authenticator code', async () => {
    mockFetch({ mfaRequiredOnLogin: true })
    renderApp()
    fireEvent.click(await screen.findByRole('button', { name: 'ログイン' }))
    fireEvent.change(screen.getByPlaceholderText('メールアドレス'), {
      target: { value: 'mfa-user@example.com' },
    })
    fireEvent.change(screen.getByPlaceholderText('12桁のログインコード'), {
      target: { value: 'abc123def456' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'ログインコードでログイン' }))
    await screen.findByPlaceholderText('6桁のコード')

    fireEvent.change(screen.getByPlaceholderText('6桁のコード'), { target: { value: '000000' } })
    fireEvent.click(screen.getByRole('button', { name: 'コードを確認してログイン' }))

    await waitFor(() => expect(screen.getByText(/認証アプリのコードが正しくありません/)).toBeInTheDocument())
    expect(localStorage.getItem('paper-assistant-token')).toBeNull()
  })
})

describe('SecuritySettings', () => {
  async function openSecurityPanel() {
    renderApp()
    await waitFor(() =>
      expect(screen.getByRole('button', { name: '🔒 セキュリティ設定' })).toBeInTheDocument()
    )
    fireEvent.click(screen.getByRole('button', { name: '🔒 セキュリティ設定' }))
    await waitFor(() => expect(screen.getByText('多要素認証(認証アプリ)')).toBeInTheDocument())
  }

  it('sets up and enables MFA with the confirmation code', async () => {
    mockFetch()
    await openSecurityPanel()

    await waitFor(() => expect(screen.getByText('現在、無効です。')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: '多要素認証を設定する' }))

    await waitFor(() => expect(screen.getByText('ABCDEFGHIJKLMNOP')).toBeInTheDocument())

    fireEvent.change(screen.getByPlaceholderText('表示された6桁のコード'), {
      target: { value: MFA_TEST_CODE },
    })
    fireEvent.click(screen.getByRole('button', { name: 'コードを確認して有効化' }))

    await waitFor(() => expect(screen.getByText(/多要素認証を有効にしました。/)).toBeInTheDocument())
    expect(screen.getByText('✓ 有効になっています')).toBeInTheDocument()
    // 既存セッションを一括失効させる仕様なので、このセッション自身は新トークンに
    // 差し替わり、ログイン画面へ飛ばされない。
    expect(localStorage.getItem('paper-assistant-token')).toBe('token-after-mfa-enable')
  })

  it('disables MFA when already enabled, given the correct code', async () => {
    mockFetch({ mfaInitialState: { enabled: true, pending: false } })
    await openSecurityPanel()

    await waitFor(() => expect(screen.getByText('✓ 有効になっています')).toBeInTheDocument())
    fireEvent.change(screen.getByPlaceholderText('無効にするには現在の6桁コード'), {
      target: { value: MFA_TEST_CODE },
    })
    fireEvent.click(screen.getByRole('button', { name: '多要素認証を無効にする' }))

    await waitFor(() => expect(screen.getByText(/多要素認証を無効にしました。/)).toBeInTheDocument())
    expect(screen.getByText('現在、無効です。')).toBeInTheDocument()
    expect(localStorage.getItem('paper-assistant-token')).toBe('token-after-mfa-disable')
  })

  it('logs out all other devices and keeps this session working with a new token', async () => {
    mockFetch()
    await openSecurityPanel()

    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'この端末以外を全てログアウトする' })).toBeInTheDocument()
    )
    fireEvent.click(screen.getByRole('button', { name: 'この端末以外を全てログアウトする' }))

    await waitFor(() =>
      expect(screen.getByText('この端末を除く、全てのログイン中の端末からログアウトしました。')).toBeInTheDocument()
    )
    expect(localStorage.getItem('paper-assistant-token')).toBe('token-after-logout-all')
  })

  it('shows recent security events', async () => {
    mockFetch({
      securityEvents: [
        { id: 1, created_at: new Date().toISOString(), event_type: 'login_failed', detail: '' },
      ],
    })
    await openSecurityPanel()

    await waitFor(() => expect(screen.getByText('ログイン失敗')).toBeInTheDocument())
  })
})

describe('getMicrosoftRedirectUri', () => {
  afterEach(() => vi.unstubAllEnvs())

  it('strips a query string that leaked into the env value', () => {
    vi.stubEnv('VITE_MICROSOFT_REDIRECT_URI', 'https://app.krasis.xyz/?checkout=cancel')
    expect(getMicrosoftRedirectUri()).toBe('https://app.krasis.xyz')
  })

  it('keeps a registered path and falls back to the origin when unset or invalid', () => {
    vi.stubEnv('VITE_MICROSOFT_REDIRECT_URI', 'https://app.krasis.xyz/auth/callback?x=1')
    expect(getMicrosoftRedirectUri()).toBe('https://app.krasis.xyz/auth/callback')
    vi.stubEnv('VITE_MICROSOFT_REDIRECT_URI', 'not a url')
    expect(getMicrosoftRedirectUri()).toBe(window.location.origin)
    vi.stubEnv('VITE_MICROSOFT_REDIRECT_URI', '')
    expect(getMicrosoftRedirectUri()).toBe(window.location.origin)
  })
})

describe('Referral codes', () => {
  it('prefills the saved invite code on sign-up and sends it with the request', async () => {
    localStorage.removeItem('paper-assistant-token')
    localStorage.setItem('thynora-ref', JSON.stringify({ code: 'DAIN01', savedAt: Date.now() }))
    renderApp()

    const referralInput = await screen.findByPlaceholderText('招待コード(任意)')
    expect(referralInput).toHaveValue('DAIN01')
    fireEvent.change(screen.getByPlaceholderText('メールアドレス'), { target: { value: 'fan@example.com' } })
    fireEvent.click(screen.getByRole('button', { name: 'メールで登録してログインコードを発行' }))

    await waitFor(() => expect(screen.getByPlaceholderText('12桁のログインコード')).toBeInTheDocument())
    const signupCall = global.fetch.mock.calls.find(([url]) => url === '/auth/code/signup')
    const body = JSON.parse(signupCall[1].body)
    expect(body.referral_code).toBe('DAIN01')
    expect(body.platform).toBe('web')
    expect(body.device_id).toBeTruthy()
    // 登録時にサーバーが紐づけたので、端末の保存分は消える(登録後に二重に送らない)
    expect(localStorage.getItem('thynora-ref')).toBeNull()
  })

  it('does not send a referral code when the field is empty', async () => {
    localStorage.removeItem('paper-assistant-token')
    renderApp()

    await screen.findByPlaceholderText('招待コード(任意)')
    fireEvent.change(screen.getByPlaceholderText('メールアドレス'), { target: { value: 'plain@example.com' } })
    fireEvent.click(screen.getByRole('button', { name: 'メールで登録してログインコードを発行' }))

    await waitFor(() => expect(screen.getByPlaceholderText('12桁のログインコード')).toBeInTheDocument())
    const body = JSON.parse(global.fetch.mock.calls.find(([url]) => url === '/auth/code/signup')[1].body)
    expect(body).toEqual({ email: 'plain@example.com' })
  })

  it('applies a saved code after signing in with another provider and shows the reward', async () => {
    localStorage.setItem('thynora-ref', JSON.stringify({ code: 'DAIN01', savedAt: Date.now() }))
    renderApp()

    expect(await screen.findByText(/招待コード DAIN01 を登録しました。PROを/)).toBeInTheDocument()
    const applyCall = global.fetch.mock.calls.find(([url]) => url === '/referral/apply')
    expect(JSON.parse(applyCall[1].body)).toMatchObject({ code: 'DAIN01', platform: 'web' })
    expect(localStorage.getItem('thynora-ref')).toBeNull()
  })

  it('forgets a saved code that is older than 30 days', async () => {
    const old = Date.now() - 31 * 24 * 60 * 60 * 1000
    localStorage.setItem('thynora-ref', JSON.stringify({ code: 'DAIN01', savedAt: old }))
    renderApp()

    await screen.findByText('今日は何をしますか?')
    expect(global.fetch.mock.calls.some(([url]) => url === '/referral/apply')).toBe(false)
    expect(localStorage.getItem('thynora-ref')).toBeNull()
  })

  it('shows the trial badge and keeps the purchase buttons during a referral trial', async () => {
    mockFetch({ usage: { ...DEFAULT_USAGE, plan: 'pro', trial_until: '2026-12-20T00:00:00+00:00' } })
    const { container } = renderApp()

    await waitFor(() => expect(container.querySelector('.topbar-plan-trial')).toHaveTextContent('体験中'))
    expect(screen.getByText(/まで無料体験中/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Proにアップグレード' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '解約・プラン管理' })).not.toBeInTheDocument()
  })
})

describe('App Review requirements', () => {
  it('lets people try the app as a guest without an account', async () => {
    localStorage.removeItem('paper-assistant-token')
    renderApp()

    fireEvent.click(await screen.findByRole('button', { name: '登録せずに試す' }))
    await waitFor(() => expect(localStorage.getItem('paper-assistant-token')).toBe('guest-token'))
    expect(global.fetch).toHaveBeenCalledWith('/auth/guest', expect.objectContaining({ method: 'POST' }))
  })

  it('shows the guest badge and a notice, and confirms before a guest logs out', async () => {
    mockFetch({ usage: { ...DEFAULT_USAGE, plan: 'guest', is_guest: true } })
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    renderApp()

    expect(await screen.findByText('GUEST')).toBeInTheDocument()
    expect(screen.getByText(/ゲストで利用中です/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Proにアップグレード' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'ログアウト' }))
    expect(confirmSpy).toHaveBeenCalled()
    expect(localStorage.getItem('paper-assistant-token')).toBe('test-token')
    confirmSpy.mockRestore()
  })

  it('shows plan name, period and price next to the purchase buttons', async () => {
    renderApp()

    await screen.findByRole('button', { name: 'Proにアップグレード' })
    expect(screen.getByText('プラン(税込)')).toBeInTheDocument()
    expect(screen.getByText('1か月ごとに自動更新・¥1,399')).toBeInTheDocument()
    expect(screen.getByText('1か月ごとに自動更新・¥3,299')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '利用規約' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'プライバシーポリシー' })).toBeInTheDocument()
  })

  it('starts account deletion from the menu and confirms it on the login screen', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    renderApp()

    fireEvent.click(await screen.findByRole('button', { name: 'アカウントを削除' }))
    fireEvent.click(await screen.findByRole('button', { name: 'アカウントを削除する' }))

    expect(await screen.findByText('アカウントを削除しました。ご利用ありがとうございました。')).toBeInTheDocument()
    expect(global.fetch).toHaveBeenCalledWith('/me', expect.objectContaining({ method: 'DELETE' }))
    expect(localStorage.getItem('paper-assistant-token')).toBeNull()
    confirmSpy.mockRestore()
  })
})

