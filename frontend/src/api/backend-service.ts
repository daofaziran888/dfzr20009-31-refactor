import { request } from './client'
import { moduleMeta } from '@/data/modules'
import type { ActionResult, EntryRow, OverviewResult, PageResult } from '@/data/types'

export { moduleMeta }

export async function listEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<PageResult> {
  const query = new URLSearchParams(filters)
  query.set('size', '200')
  const items: EntryRow[] = []
  for (let page = 1; ; page++) {
    query.set('page', String(page))
    const response = await request(`/api/${key}?${query}`)
    if (!response.ok) throw new Error('业务数据读取失败')
    const result: PageResult = await response.json()
    items.push(...result.items)
    if (!result.items.length || items.length >= result.total) {
      return { ...result, items, total: items.length }
    }
  }
}

export async function createEntry(
  key: string,
  values: Record<string, string>,
): Promise<ActionResult> {
  const response = await request(`/api/${key}`, {
    method: 'POST',
    body: JSON.stringify({ values }),
  })
  return await response.json()
}

export async function runAction(
  key: string,
  id: number,
  action: string,
  idempotencyKey?: string,
): Promise<ActionResult> {
  const response = await request(`/api/${key}/${id}/actions`, {
    method: 'POST',
    body: JSON.stringify({
      action,
      // 断线重发同一次动作时带回同一凭据，服务端只回查原受理结果。
      ...(idempotencyKey ? { idempotency_key: idempotencyKey } : {}),
    }),
  })
  return await response.json()
}

export type PreviewResult = {
  ok: boolean
  message: string
  preview_only: boolean
  preview_receipt_id: number
  eligibility: {
    eligible: boolean
    code: string
    reason: string
    funding: Record<string, string | number | boolean> | null
  } | null
}

/** 开课预看：只读核验并留预看凭据，不触发状态流转，不能当成已经开课。 */
export async function previewStart(
  key: string,
  id: number,
  idempotencyKey?: string,
): Promise<PreviewResult> {
  const response = await request(`/api/${key}/${id}/preview`, {
    method: 'POST',
    body: JSON.stringify(idempotencyKey ? { idempotency_key: idempotencyKey } : {}),
  })
  if (!response.ok) throw new Error('开课预看失败')
  return await response.json()
}

/** 生成一次动作的幂等凭据，断线重发保持同一次受理。 */
export function newIdempotencyKey(prefix = 'act'): string {
  if (typeof crypto !== 'undefined' && 'randomUUID' in crypto) {
    return `${prefix}-${crypto.randomUUID()}`
  }
  return `${prefix}-${Date.now()}-${Math.random().toString(16).slice(2)}`
}

export async function downloadEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<void> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}/export?${query}`)
  if (!response.ok) throw new Error('业务数据导出失败')
  const url = URL.createObjectURL(await response.blob())
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = `${key}.csv`
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  URL.revokeObjectURL(url)
}

export async function loadOverview(): Promise<OverviewResult> {
  const response = await request('/api/overview')
  if (!response.ok) throw new Error('运营概览读取失败')
  return await response.json()
}
