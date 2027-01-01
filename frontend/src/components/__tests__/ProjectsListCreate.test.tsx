import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import ProjectsList from '@/pages/ProjectsList'
import { projectsAPI } from '@/api/client'

vi.mock('@/api/client', () => ({
  projectsAPI: { getAll: vi.fn(), create: vi.fn() },
  tasksAPI: { getAll: vi.fn().mockResolvedValue({ data: [] }) },
}))

let container: HTMLDivElement
let root: Root

beforeEach(() => {
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
  vi.mocked(projectsAPI.getAll).mockResolvedValue({
    data: { items: [], page: 1, per_page: 24, total: 0, total_pages: 1, has_next: false, has_previous: false },
  } as never)
})

afterEach(() => {
  act(() => root.unmount())
  container.remove()
  vi.restoreAllMocks()
})

const type = async (selector: string, value: string) => {
  const input = container.querySelector<HTMLInputElement>(selector)!
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value)
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
}

it('uses an existing folder, and keeps the form with the reason when refused', async () => {
  vi.mocked(projectsAPI.create).mockRejectedValue({
    response: { data: { detail: 'Another project already uses this folder.' } },
  })
  const alert = vi.spyOn(window, 'alert').mockImplementation(() => undefined)
  await act(async () => {
    root.render(<MemoryRouter><ProjectsList /></MemoryRouter>)
  })
  await act(async () => {
    Array.from(container.querySelectorAll('button'))
      .find((button) => button.textContent?.includes('New Project'))!
      .click()
  })
  await type('input[placeholder="My Project"]', 'Shop')
  await type('#project-folder', 'shop-app')
  await act(async () => {
    container.querySelector('form')!.dispatchEvent(
      new Event('submit', { bubbles: true, cancelable: true })
    )
  })

  expect(projectsAPI.create).toHaveBeenCalledWith(
    expect.objectContaining({ name: 'Shop', workspace_path: 'shop-app' })
  )
  expect(alert).toHaveBeenCalledWith('Another project already uses this folder.')
  expect(container.querySelector<HTMLInputElement>('#project-folder')!.value).toBe('shop-app')
})
