import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { createApi, type PrdFull, type PrdStatus } from '../lib/api'
import { PrdView } from './PrdView'

const CAND = { id: 'c1', rank: 1, title: 'Broker tooling', pitch: 'p', scorecard: null, sources: [] }

const DOC = {
  title: 'Broker tooling',
  summary: 'A summary body.',
  problem: 'A problem body.',
  goals: ['Goal one'],
  core_concepts: [{ name: 'Reminder', description: 'A nudge' }],
  user_stories: [
    { id: 'US-01', title: 'Quote', as_a: 'broker', i_want: 'quotes', so_that: 'I win' },
  ],
  functional_requirements: [{ id: 'FR-01', area: 'Quotes', requirement: 'Generate quotes' }],
}

function row(status: PrdStatus, over: Partial<PrdFull> = {}): PrdFull {
  return {
    id: 'p1',
    candidate_id: 'c1',
    run_id: 'r1',
    status,
    thread_id: 't1',
    turn_count: 3,
    compile_run_id: null,
    prd: null,
    failure_reason: null,
    ...over,
  }
}

type Handler = (url: string, init: RequestInit) => Response | Promise<Response>
let handler: Handler
const calls: { url: string; method: string; auth: string | null }[] = []

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

function mountWith(prds: PrdFull[]) {
  // GET /prds/p1 returns each row in turn, then the last one repeatedly.
  let i = 0
  handler = (url, init) => {
    const method = init.method ?? 'GET'
    if (url.endsWith('/candidates/c1/prd') && method === 'POST')
      return json({ ...row('interviewing'), max_turns: 15, messages: [{ role: 'assistant', content: 'Hello' }] })
    if (url.endsWith('/prds/p1') && method === 'GET') return json(prds[Math.min(i++, prds.length - 1)])
    if (url.endsWith('/prds/p1/draft')) return json(row('drafting'))
    if (url.endsWith('/prds/p1/finalise')) return json(row('final', { prd: DOC }))
    if (url.endsWith('/prd.md'))
      return new Response('# md', {
        headers: { 'Content-Disposition': 'attachment; filename="broker-tooling.md"' },
      })
    return json({}, 404)
  }
  const api = createApi(() => 'tok')
  return render(<PrdView api={api} candidate={CAND} onBack={() => undefined} />)
}

beforeEach(() => {
  calls.length = 0
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init: RequestInit = {}) => {
      const headers = (init.headers ?? {}) as Record<string, string>
      calls.push({ url, method: init.method ?? 'GET', auth: headers.Authorization ?? null })
      return handler(url, init)
    }),
  )
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

// The panel's buttons stay disabled until the opening requests have finished.
async function enabledButton(name: string): Promise<HTMLElement> {
  const button = await screen.findByRole('button', { name })
  await waitFor(() => expect(button).toBeEnabled())
  return button
}

// Holds the response of one route until release() is called.
function hold(suffix: string, body: unknown): () => void {
  let release = () => {}
  const gate = new Promise<void>((resolve) => {
    release = resolve
  })
  const next = handler
  handler = (url, init) => (url.endsWith(suffix) ? gate.then(() => json(body)) : next(url, init))
  return release
}

describe('PRD draft panel', () => {
  it('no draft or finalise request while a chat reply is in flight', async () => {
    mountWith([row('draft', { prd: DOC })])
    await enabledButton('Update draft')
    const release = hold('/prds/p1/messages', { ...row('draft'), max_turns: 15, reply: 'Noted' })
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'More' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    expect(screen.getByRole('button', { name: 'Update draft' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Mark final' })).toBeDisabled()
    await act(async () => release())
    expect(screen.getByRole('button', { name: 'Update draft' })).toBeEnabled()
    expect(screen.getByRole('button', { name: 'Mark final' })).toBeEnabled()
  })

  it('no chat message while a draft request is in flight', async () => {
    mountWith([row('interviewing')])
    const update = await enabledButton('Update draft')
    const release = hold('/prds/p1/draft', row('drafting'))
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'More' } })
    fireEvent.click(update)
    expect(screen.getByRole('button', { name: 'Send' })).toBeDisabled()
    fireEvent.keyDown(screen.getByRole('textbox'), { key: 'Enter', ctrlKey: true })
    expect(calls.some((c) => c.url.endsWith('/prds/p1/messages'))).toBe(false)
    await act(async () => release())
    expect(screen.getByText(/Drafting the PRD/)).toBeInTheDocument()
  })

  it('interviewing with no draft: Update draft, no Mark final or download', async () => {
    mountWith([row('interviewing')])
    await screen.findByText('Hello')
    expect(await screen.findByText(/No draft yet/)).toBeInTheDocument()
    await enabledButton('Update draft')
    expect(screen.queryByRole('button', { name: 'Mark final' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Download markdown' })).toBeNull()
  })

  it('draft: renders every section and offers Mark final, which calls finalise', async () => {
    mountWith([row('draft', { prd: DOC })])
    expect(await screen.findByText('A summary body.')).toBeInTheDocument()
    // Same headings, same order, as render_prd_markdown.
    expect(screen.getAllByRole('heading', { level: 4 }).map((h) => h.textContent)).toEqual([
      'Summary', 'Problem', 'Goals', 'Non-Goals', 'Personas', 'Core Concepts', 'User Stories',
      'Functional Requirements', 'UX Surfaces', 'Permissions', 'Data Model Alignment',
      'API Expectations', 'Events And Audit', 'Success Metrics', 'Edge Cases',
      'Open Questions', 'Sources',
    ])
    expect(screen.getByText('Reminder').closest('li')).toHaveTextContent('Reminder: A nudge')
    expect(screen.getByText(/US-01: Quote/)).toBeInTheDocument()
    expect(screen.getByText('FR-01')).toBeInTheDocument()

    fireEvent.click(await enabledButton('Mark final'))
    expect(await screen.findByText('This PRD is final.')).toBeInTheDocument()
    expect(calls.some((c) => c.url.endsWith('/prds/p1/finalise') && c.method === 'POST')).toBe(true)
    expect(screen.queryByRole('button', { name: 'Mark final' })).toBeNull()
  })

  it('final: shows the draft and the final note', async () => {
    mountWith([row('final', { prd: DOC })])
    expect(await screen.findByText('This PRD is final.')).toBeInTheDocument()
    expect(screen.getByText('A problem body.')).toBeInTheDocument()
  })

  it('Update draft requests a draft, then polls until it is a draft', async () => {
    mountWith([row('interviewing'), row('drafting'), row('draft', { prd: DOC })])
    const update = await enabledButton('Update draft')
    vi.useFakeTimers({ shouldAdvanceTime: true })
    fireEvent.click(update)
    await waitFor(() => expect(calls.some((c) => c.url.endsWith('/prds/p1/draft'))).toBe(true))
    await screen.findByRole('status')
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3100)
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3100)
    })
    expect(await screen.findByText('A summary body.')).toBeInTheDocument()
    const before = calls.length
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10000)
    })
    expect(calls.length).toBe(before) // polling stopped
  })

  it('failed with a previous draft: reason, previous draft and a retry', async () => {
    mountWith([row('failed', { prd: DOC, failure_reason: 'The draft failed to compile.' })])
    expect(await screen.findByText('The draft failed to compile.')).toBeInTheDocument()
    expect(screen.getByText('A summary body.')).toBeInTheDocument()
    expect(screen.getByText(/previous draft/)).toBeInTheDocument()
    fireEvent.click(await enabledButton('Retry'))
    await waitFor(() => expect(calls.some((c) => c.url.endsWith('/prds/p1/draft'))).toBe(true))
  })

  it('failed without a previous draft: reason and retry, no draft', async () => {
    mountWith([row('failed', { failure_reason: 'Never started.' })])
    expect(await screen.findByText('Never started.')).toBeInTheDocument()
    expect(screen.queryByText('A summary body.')).toBeNull()
    expect(screen.queryByText(/previous draft/)).toBeNull()
    await enabledButton('Retry')
  })

  it('Download markdown fetches the .md route with the bearer token and saves it', async () => {
    const createObjectURL = vi.fn(() => 'blob:x')
    const revoke = vi.fn()
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL, revokeObjectURL: revoke }))
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined)
    mountWith([row('draft', { prd: DOC })])
    fireEvent.click(await screen.findByRole('button', { name: 'Download markdown' }))
    await waitFor(() => expect(click).toHaveBeenCalled())
    const md = calls.find((c) => c.url === '/api/v1/plugins/idea-scout/candidates/c1/prd.md')
    expect(md?.auth).toBe('Bearer tok')
    expect(createObjectURL).toHaveBeenCalled()
    click.mockRestore()
  })
})
