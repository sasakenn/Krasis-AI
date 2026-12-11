import { beforeEach, describe, expect, it } from 'vitest'
import {
  REFERRAL_KEEP_DAYS,
  captureReferralFromUrl,
  clearPendingReferral,
  getDeviceId,
  getPendingReferral,
  savePendingReferral,
} from './referral'

const DAY = 24 * 60 * 60 * 1000

describe('referral storage', () => {
  beforeEach(() => localStorage.clear())

  it('saves codes in upper case and ignores malformed ones', () => {
    expect(savePendingReferral(' dain01 ')).toBe('DAIN01')
    expect(getPendingReferral()).toBe('DAIN01')
    expect(savePendingReferral('x')).toBeNull()
    expect(savePendingReferral('日本語コード')).toBeNull()
    expect(getPendingReferral()).toBe('DAIN01')
  })

  it(`keeps a code for ${REFERRAL_KEEP_DAYS} days and then forgets it`, () => {
    const savedAt = 1_000_000_000_000
    savePendingReferral('DAIN01', savedAt)
    expect(getPendingReferral(savedAt + (REFERRAL_KEEP_DAYS - 1) * DAY)).toBe('DAIN01')
    expect(getPendingReferral(savedAt + (REFERRAL_KEEP_DAYS + 1) * DAY)).toBeNull()
    expect(localStorage.getItem('thynora-ref')).toBeNull()
  })

  it('clears a saved code', () => {
    savePendingReferral('DAIN01')
    clearPendingReferral()
    expect(getPendingReferral()).toBeNull()
  })

  it('keeps the same device id across calls', () => {
    const id = getDeviceId()
    expect(id).toMatch(/^[A-Za-z0-9-]{8,64}$/)
    expect(getDeviceId()).toBe(id)
  })

  it('captures ?ref= from the URL and removes it, keeping other parameters', () => {
    const calls = []
    const location = { search: '?ref=dain01&utm_source=x', pathname: '/', hash: '#top' }
    const history = { state: null, replaceState: (...args) => calls.push(args) }
    expect(captureReferralFromUrl(location, history)).toBe('DAIN01')
    expect(getPendingReferral()).toBe('DAIN01')
    expect(calls[0][2]).toBe('/?utm_source=x#top')
  })

  it('does nothing without ?ref=', () => {
    const history = { state: null, replaceState: () => { throw new Error('should not be called') } }
    expect(captureReferralFromUrl({ search: '?checkout=success', pathname: '/', hash: '' }, history)).toBeNull()
  })
})
