// Bytes ↔ base64: the plugin backend carries assets as base64 strings (ctx.rest is JSON).

export function toBase64(bytes: Uint8Array): string {
  let binary = ''
  const chunk = 0x8000

  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk))
  }

  return btoa(binary)
}

export function fromBase64(text: string): Uint8Array {
  const binary = atob(text)
  const out = new Uint8Array(binary.length)

  for (let i = 0; i < binary.length; i += 1) {
    out[i] = binary.charCodeAt(i)
  }

  return out
}

/** The editor sends bytes as a Uint8Array, an ArrayBuffer, or (structured-clone quirks) a plain
 *  index → byte object; anything else is refused. */
export function asBytes(value: unknown): Uint8Array {
  if (value instanceof Uint8Array) {
    return value
  }

  if (value instanceof ArrayBuffer) {
    return new Uint8Array(value)
  }

  if (ArrayBuffer.isView(value)) {
    return new Uint8Array(value.buffer, value.byteOffset, value.byteLength)
  }

  if (value && typeof value === 'object') {
    return Uint8Array.from(Object.values(value as Record<string, number>))
  }

  throw new Error('expected bytes')
}
