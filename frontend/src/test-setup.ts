import "@testing-library/jest-dom"
import { configure } from "@testing-library/react"

// findBy*/waitFor default to 1000 ms. Under full parallel load the first render of a
// chart-heavy tree (jsdom + recharts + lazy chunk transform) takes 1.1-1.4 s of CPU-starved
// wall time, so correct tests time out. Raise only the poll ceiling; assertions unchanged
// and passing tests still resolve as soon as the condition holds.
configure({ asyncUtilTimeout: 5000 })

// jsdom has no layout observer; keep responsive chart lifecycles testable.
if (!globalThis.ResizeObserver) {
  globalThis.ResizeObserver = class implements ResizeObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
}
