// Types for the slice of @hermes/plugin-sdk (Hermes Desktop's plugin SDK) this plugin uses. The real
// module is provided by Desktop at runtime (esbuild marks it external); the full contract lives in
// hermes-agent apps/desktop/src/sdk. Members newer than the oldest supported Desktop are optional and
// feature-detected in src/.
declare module '@hermes/plugin-sdk' {
  import type { CSSProperties, ReactNode, Ref } from 'react'

  export interface PluginRestOptions {
    body?: unknown
    method?: string
    timeoutMs?: number
  }

  export interface PluginOs {
    openExternal: (url: string) => Promise<boolean>
  }

  export interface ReadableAtom<T> {
    get: () => T
    subscribe: (fn: (value: T) => void) => () => void
  }

  export interface PluginContribution {
    area: string
    data: unknown
    id: string
  }

  /** One `ctx.request_client(session_id, name, payload)` from this plugin's Python half. */
  export interface PluginRequest {
    /** Leave the request to another window: `return request.decline()`. */
    decline: () => unknown
    name: string
    payload: unknown
    sessionId: string
    /** Aborted once the Python half stopped waiting (older hosts: absent). */
    signal?: AbortSignal
    /** The chat belongs to the profile `ctx.rest` talks to (older hosts: absent). */
    windowServesProfile?: boolean
    windowShowsSession: boolean
  }

  export interface PluginContext {
    readonly pluginId: string
    addEventListener: (target: EventTarget, type: string, listener: EventListener, options?: AddEventListenerOptions | boolean) => void
    onDispose: (fn: () => void) => void
    onRequest?: (name: string, handler: (request: PluginRequest) => Promise<unknown> | unknown) => () => void
    os: PluginOs
    registerMany: (contributions: PluginContribution[]) => () => void
    rest: <T = unknown>(path: string, init?: PluginRestOptions) => Promise<T>
  }

  export interface HermesPlugin {
    description?: string
    id: string
    name: string
    register: (ctx: PluginContext) => void
  }

  export interface WorkspaceOptions {
    minWidth?: string
    onClose?: () => void
    render: () => ReactNode
    /** 'tool-panel': the redesign's right-hand side panel, beside Overview / Files / Terminal / Browser. */
    surface?: 'tool-panel' | 'workspace'
    tabLead?: () => ReactNode
    title?: string
  }

  export const PALETTE_AREA: string
  export const host: {
    notify: (input: { kind?: 'error' | 'info' | 'success' | 'warning'; message: string; title?: string }) => void
    openWorkspace?: (id: string, options: WorkspaceOptions) => () => void
    state: {
      focusedSessionId?: ReadableAtom<null | string>
    }
  }

  export function Button(props: {
    children?: ReactNode
    onClick?: () => void
    size?: 'icon' | 'lg' | 'sm' | 'xs'
    variant?: 'default' | 'ghost' | 'outline' | 'secondary'
  }): ReactNode

  export function Codicon(props: { name: string; size?: number; style?: CSSProperties }): ReactNode

  export function SandboxedFrame(props: {
    ref?: Ref<HTMLIFrameElement>
    sandbox?: string
    siteOrigin?: boolean
    src?: string
    srcDoc?: string
    style?: CSSProperties
    title: string
  }): ReactNode

  /** The sandbox SandboxedFrame applies (present on Desktops that support `siteOrigin`). */
  export const frameSandboxFor: ((src: string | undefined, sandbox: string | undefined, siteOrigin: boolean | undefined) => string) | undefined
}
