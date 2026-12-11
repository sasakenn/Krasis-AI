// 招待コード(インフルエンサー施策)の、端末側での保存と読み出し。
// ?ref=CODE 付きのリンクから来た人が、その場で登録せずに離脱しても、30日以内に登録すれば
// コードが自動で入るように、localStorageに保存しておく。ストレージが使えない環境では何もしない。

const REF_STORAGE_KEY = 'thynora-ref'
const DEVICE_STORAGE_KEY = 'thynora-device-id'
export const REFERRAL_KEEP_DAYS = 30
const CODE_PATTERN = /^[A-Z0-9_-]{3,32}$/

export function normalizeReferralCode(raw) {
  return String(raw || '').trim().toUpperCase()
}

export function savePendingReferral(code, now = Date.now()) {
  const normalized = normalizeReferralCode(code)
  if (!CODE_PATTERN.test(normalized)) return null
  try {
    localStorage.setItem(REF_STORAGE_KEY, JSON.stringify({ code: normalized, savedAt: now }))
  } catch {
    // 保存できなくても、入力欄に手で入れれば使える
  }
  return normalized
}

export function getPendingReferral(now = Date.now()) {
  try {
    const raw = localStorage.getItem(REF_STORAGE_KEY)
    if (!raw) return null
    const data = JSON.parse(raw)
    if (!data?.code || !data?.savedAt || now - data.savedAt > REFERRAL_KEEP_DAYS * 24 * 60 * 60 * 1000) {
      localStorage.removeItem(REF_STORAGE_KEY)
      return null
    }
    return data.code
  } catch {
    return null
  }
}

export function clearPendingReferral() {
  try {
    localStorage.removeItem(REF_STORAGE_KEY)
  } catch {
    // 何もしない
  }
}

// 同じ端末からの大量登録を見つけるための、端末ごとのランダムなID(個人を特定する情報は含まない)
export function getDeviceId() {
  try {
    let id = localStorage.getItem(DEVICE_STORAGE_KEY)
    if (!id) {
      id = typeof crypto !== 'undefined' && crypto.randomUUID ? crypto.randomUUID() : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`
      localStorage.setItem(DEVICE_STORAGE_KEY, id)
    }
    return id
  } catch {
    return null
  }
}

// URLの ?ref=CODE を読み取って保存し、URLからは取り除く(共有やブックマークで広がらないように)。
// 戻り値は保存したコード(無ければnull)。
export function captureReferralFromUrl(location = window.location, history = window.history) {
  let params
  try {
    params = new URLSearchParams(location.search)
  } catch {
    return null
  }
  const ref = params.get('ref')
  if (!ref) return null
  const code = savePendingReferral(ref)
  params.delete('ref')
  const query = params.toString()
  try {
    history.replaceState(history.state, '', `${location.pathname}${query ? `?${query}` : ''}${location.hash || ''}`)
  } catch {
    // URLを書き換えられなくても、コードの保存はできている
  }
  return code
}
