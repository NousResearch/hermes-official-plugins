// The capturer's screenshot path calls Buffer.from; pages have no Buffer, and the bundle must not add a global.
export { Buffer } from 'buffer'
