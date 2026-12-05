---
name: spec-kit
description: "GitHub Spec Kit (github.com/github/spec-kit) Specification-Driven Development (SDD) skill. Enforces structured specification-first development before code generation to prevent goal deviation, hallucinations, scope creep, and architectural drift. Directs agents to specify intent, generate structured plans, create dependency-tracked tasks, and verify against acceptance criteria on priority."
---

# GitHub Spec Kit (Specification-Driven Development)

## Core Philosophy
The primary source of truth is the **Specification**, not ad-hoc code ("vibe coding").
Before writing code or executing major modifications, the AI agent must establish and adhere to the specification contract.

```
[User Intent] -> [Specify (/specify)] -> [Technical Plan (/plan)] -> [Task Decomposition (/tasks)] -> [Implementation (/implement)] -> [Verification (/verify)]
```

## Mandatory Lifecycle Gates

### 1. Specification Phase (`/specify`)
- **Goal Statement**: What exact problem is being solved?
- **User Personas & Journeys**: Who is this for and what is the target interaction?
- **Functional Requirements**: Unambiguous, numbered functional expectations.
- **Non-Functional Requirements**: Performance, latency (<400ms Doherty threshold), accessibility (WCAG 2.2 AA), cross-device responsiveness.
- **Constraints & Guardrails**: Allowed libraries, forbidden patterns, YAGNI constraints.

### 2. Planning Phase (`/plan`)
- **System Architecture**: Data flow, state management, component tree.
- **Design Tokens & System**: Fonts, colors, border radii, motion curves, theme presets.
- **Technology & Dependencies**: Minimal dependencies; prioritize native APIs and existing packages (Ponytail ladder).
- **Edge Cases & Failure Modes**: Error states, offline/slow network, fallback content.

### 3. Task Decomposition Phase (`/tasks`)
- Granular, atomic, testable units of work.
- Strict dependency ordering (prerequisites must complete first).
- Verification checkpoints for each task.

### 4. Implementation Phase (`/implement`)
- Execute task by task without deviating from the approved specification.
- If an unexpected blocker or architectural pivot arises, STOP and update the specification first before altering code.

### 5. Verification Phase (`/verify`)
- Zero-error TypeScript compilation (`tsc --noEmit`).
- Production build validation (`next build`).
- Visual and interaction audit against aesthetic guidelines and UX laws.

## Spec-Kit Guardrails
1. **Never Deviate From Goal**: Always check the root user request and specification checklist before closing a turn.
2. **Preserve Documentation**: Maintain `.agents/` and `.specify/` tracking files on every interaction.
3. **Ponytail Ladder Synergy**: Apply the simplest, most performant solution that satisfies the specification contract.
