// Minimal ambient types for the parts of `@hermes/plugin-sdk` this plugin uses (typecheck only; the host
// supplies the real module at runtime). Shapes mirror apps/desktop/src/sdk.
import type { ComponentProps, ReactNode } from 'react'

export interface PluginContribution {
  area: string
  data?: unknown
  id: string
  order?: number
  render?: () => ReactNode
}
export interface PluginContext {
  onDispose: (fn: () => void) => void
  registerMany: (contributions: PluginContribution[]) => () => void
}
export interface HermesPlugin {
  description?: string
  id: string
  name: string
  register: (ctx: PluginContext) => void
}
export const PALETTE_AREA: string
export const ROUTES_AREA: string
export const SIDEBAR_NAV_AREA: string
export const host: {
  navigate: (path: string) => void
  openSession: (id: string) => Promise<void>
  request: <T>(method: string, params?: Record<string, unknown>, timeoutMs?: number) => Promise<T>
  notify: (input: { kind: 'error' | 'info' | 'success' | 'warning'; message: string }) => string
}
export const queryClient: {
  getQueryData: <T>(key: unknown[]) => T | undefined
  setQueryData: (key: unknown[], data: unknown) => void
}
export function useQuery<T>(options: {
  queryFn: () => Promise<T>
  queryKey: unknown[]
  refetchInterval?: number
  retry?: (failureCount: number, error: unknown) => boolean
}): { data: T | undefined; error: unknown }
export function Button(
  props: ComponentProps<'button'> & {
    size?: 'default' | 'icon' | 'sm'
    variant?: 'default' | 'ghost' | 'outline' | 'secondary'
  }
): ReactNode
export function Codicon(props: { name: string; size?: number }): ReactNode
export function SegmentedControl<T extends string>(props: {
  onChange: (id: T) => void
  options: ReadonlyArray<{ id: T; label: ReactNode }>
  value: T
}): ReactNode
