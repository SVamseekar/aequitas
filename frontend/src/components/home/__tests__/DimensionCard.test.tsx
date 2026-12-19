import { render, screen } from "@testing-library/react"
import { MemoryRouter, Route, Routes } from "react-router"
import { DimensionCard } from "../DimensionCard"
import { describe, expect, it } from "vitest"
import { formatHeadline } from "../formatHeadline"
import type { DimensionOverview } from "@/api/types"

const dim = (id: string, value: number | null, label = "Gini"): DimensionOverview => ({
  id,
  name: id,
  headline_stat: { value, label, severity: "low" },
  summary: "",
  route: `/${id}`,
})

describe("formatHeadline", () => {
  it("renders Unavailable for a missing headline on every dimension, never a stand-in 0", () => {
    for (const id of ["equity", "correlations", "economic", "scenarios", "service_quality"]) {
      expect(formatHeadline(dim(id, null))).toBe("Unavailable")
    }
    expect(formatHeadline(dim("equity", Number.NaN))).toBe("Unavailable")
  })

  it("keeps a real zero as a reading", () => {
    expect(formatHeadline(dim("correlations", 0, "r"))).toBe("0.000")
  })
})

it("shows the Ireland headline coefficient at four places", () => {
  render(<MemoryRouter initialEntries={["/app/ireland"]}>
    <Routes><Route path="/app/:country" element={<DimensionCard dim={dim("correlations", 0.2996, "r")} />} /></Routes>
  </MemoryRouter>)
  expect(screen.getByText("0.2996")).toBeVisible()
})
