/** Store chat: polling must not lose, duplicate or pile up messages. */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, act, fireEvent } from '@testing-library/react'

vi.mock('../api/chat.js', () => ({
  listMessages: vi.fn(), sendMessage: vi.fn(), deleteMessage: vi.fn(),
}))
vi.mock('../context/AuthContext.jsx', () => ({
  useAuth: () => ({ user: { user_id: 1, name: 'The Owner', role: 'owner' } }),
}))

import * as chatApi from '../api/chat.js'
import Chat from '../pages/Chat.jsx'

const msg = (id, body, senderId = 2) => ({
  message_id: id, body, date: '2026-09-21', time: '12:00:00', deleted: false,
  reply_to: null, sender: { user_id: senderId, name: 'Rahim', role: 'employee', photo: null },
})
const advance = (ms) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })

function setHidden(value) {
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => value })
  document.dispatchEvent(new Event('visibilitychange'))
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.useFakeTimers()
})
afterEach(() => {
  delete document.hidden
  vi.useRealTimers()
})

describe('Chat polling', () => {
  it('still fetches a colleague message sent just before our own', async () => {
    chatApi.listMessages.mockResolvedValueOnce([msg(10, 'first')]).mockResolvedValue([])
    chatApi.sendMessage.mockResolvedValue(msg(12, 'mine', 1))
    render(<Chat />)
    await advance(0)

    const input = screen.getByRole('textbox')
    fireEvent.change(input, { target: { value: 'mine' } })
    await act(async () => { fireEvent.submit(input.closest('form')) })

    // Message 11 was written before ours but not polled yet.
    chatApi.listMessages.mockResolvedValueOnce([msg(11, 'colleague'), msg(12, 'mine', 1)])
    await advance(3000)
    expect(chatApi.listMessages).toHaveBeenLastCalledWith({ afterId: 10 })
    expect(screen.getAllByText('mine')).toHaveLength(1)
    const text = document.body.textContent
    expect(text.indexOf('colleague')).toBeGreaterThan(-1)
    expect(text.indexOf('colleague')).toBeLessThan(text.indexOf('mine'))
  })

  it('never has two polls in flight', async () => {
    chatApi.listMessages.mockReturnValue(new Promise(() => {}))
    render(<Chat />)
    await advance(30000)
    expect(chatApi.listMessages).toHaveBeenCalledTimes(1)
  })

  it('stops while the tab is hidden and catches up when shown', async () => {
    chatApi.listMessages.mockResolvedValue([])
    render(<Chat />)
    await advance(0)
    await act(async () => { setHidden(true) })
    await advance(30000)
    expect(chatApi.listMessages).toHaveBeenCalledTimes(1)
    await act(async () => { setHidden(false) })
    expect(chatApi.listMessages).toHaveBeenCalledTimes(2)
  })
})
