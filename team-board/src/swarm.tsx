/**
 * One task's agents, drawn as the tree they really are: a dot per agent, a line to whoever spawned it, and
 * in each dot the number of tools that agent has used.
 * A pulse travels up a line when that agent used a tool. No tool call, no pulse: nothing here moves for show.
 */
import { useEffect, useRef } from 'react'

import { agentRadius, placeSwarm, swarmHeight } from './layout'
import type { Run } from './types'

const stillMotion = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches
/** Counts arrive in batches; draw at most this many pulses per agent per refresh. */
const MAX_PULSES = 4

export function Swarm({ run, width }: { run: Run; width: number }) {
  const layer = useRef<SVGGElement>(null)
  const seen = useRef(new Map<number, number>())
  const spots = placeSwarm(run.agents, width)

  useEffect(() => {
    for (const agent of run.agents) {
      const before = seen.current.get(agent.id)
      seen.current.set(agent.id, agent.tools)

      // The first sight of an agent is history, not activity.
      if (before === undefined || agent.tools <= before || !layer.current || stillMotion()) {
        continue
      }

      const from = spots.get(agent.id)
      const to = agent.parent === null ? { x: width / 2, y: 0 } : spots.get(agent.parent)

      if (!from || !to) {
        continue
      }

      for (let n = 0; n < Math.min(MAX_PULSES, agent.tools - before); n += 1) {
        const dot = document.createElementNS('http://www.w3.org/2000/svg', 'circle')
        dot.setAttribute('r', '3.5')
        dot.setAttribute('fill', 'var(--ui-green)')
        layer.current.append(dot)
        const move = dot.animate(
          [
            { opacity: 0, transform: `translate(${from.x}px, ${from.y}px)` },
            { offset: 0.2, opacity: 1 },
            { opacity: 0, transform: `translate(${to.x}px, ${to.y}px)` }
          ],
          { delay: n * 260, duration: 720, easing: 'ease-in-out', fill: 'both' }
        )
        move.onfinish = () => dot.remove()
        move.oncancel = () => dot.remove()
      }
    }
  })

  const live = run.agents.filter(a => a.state === 'running').length
  const tools = run.agents.reduce((n, a) => n + a.tools, 0)

  return (
    <svg
      aria-label={`${live} of ${run.agents.length} agents running, ${tools} tool calls`}
      data-agents={run.agents.length}
      data-live={live}
      data-tools={tools}
      height={swarmHeight(run)}
      role="img"
      style={{ display: 'block', overflow: 'visible' }}
      width={width}
    >
      {run.agents.map(agent => {
        const at = spots.get(agent.id)!
        const up = agent.parent === null ? { x: width / 2, y: 0 } : spots.get(agent.parent)!
        const running = agent.state === 'running'
        const mid = (at.y + up.y) / 2

        return (
          <path
            d={`M${at.x},${at.y} C${at.x},${mid} ${up.x},${mid} ${up.x},${up.y}`}
            fill="none"
            key={`line-${agent.id}`}
            stroke="var(--ui-green)"
            strokeOpacity={running ? 0.55 : 0.18}
            strokeWidth={1.75}
          />
        )
      })}
      <g ref={layer} />
      {run.agents.map(agent => {
        const at = spots.get(agent.id)!
        const running = agent.state === 'running'
        const main = agent.parent === null
        const radius = agentRadius(run.agents, agent, width)

        return (
          <g key={agent.id} transform={`translate(${at.x} ${at.y})`}>
            <title>
              {`${main ? 'Main agent' : 'Subagent'}, ${running ? 'running' : 'finished'}, ${agent.tools} tool calls`}
            </title>
            <circle
              fill={
                running
                  ? 'color-mix(in srgb, var(--ui-green) 28%, var(--ui-bg-editor, var(--ui-surface-background)))'
                  : 'var(--ui-bg-editor, var(--ui-surface-background))'
              }
              r={radius}
              stroke="var(--ui-green)"
              strokeOpacity={running ? 1 : 0.4}
              // Thinner on small dots, so a wide swarm's dots never paint over each other.
              strokeWidth={Math.min(1.75, radius / 2)}
            />
            {radius >= 7 && (
              <text
                dominantBaseline="central"
                fill="var(--ui-text-primary)"
                fillOpacity={running ? 1 : 0.55}
                fontSize={Math.min(radius, main ? 11 : 9.5)}
                fontWeight={600}
                textAnchor="middle"
              >
                {agent.tools}
              </text>
            )}
          </g>
        )
      })}
    </svg>
  )
}
