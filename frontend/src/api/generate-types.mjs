import { execFileSync } from "node:child_process"
import { readFileSync, writeFileSync } from "node:fs"
import { fileURLToPath } from "node:url"

const frontend = new URL("../../", import.meta.url)
const destination = new URL("types.ts", import.meta.url)
const openapi = JSON.parse(execFileSync("uv", [
  "run", "python", "-c",
  "import json, sys; from aequitas.api.app import create_app; json.dump(create_app().openapi(), sys.stdout)",
], { cwd: fileURLToPath(new URL("../", frontend)), encoding: "utf8", maxBuffer: 8 * 1024 * 1024 }))

const endpoints = [
  "/overview", "/sections", "/reach", "/reach/bands", "/destinations",
  "/export/pack.json", "/score", "/time", "/ops", "/packs", "/map", "/provenance/{metric_id}", "/lsoa/{table}",
]
const schemas = openapi.components.schemas
const references = new Set()
const primitives = { boolean: "boolean", integer: "number", number: "number", string: "string", null: "null" }
const union = (members) => [...new Set(members)].join(" | ")

function render(schema, level = 0) {
  if (schema === true) return "unknown"
  if (schema === false) return "never"
  if (schema.$ref) {
    const name = schema.$ref.replace(/^#\/components\/schemas\//, "")
    if (!(name in schemas)) throw new Error(`Unresolved OpenAPI reference ${schema.$ref}`)
    references.add(name)
    return name
  }
  if ("const" in schema) return JSON.stringify(schema.const)
  if (schema.enum) return union(schema.enum.map((value) => JSON.stringify(value)))
  if (schema.anyOf || schema.oneOf) {
    return union((schema.anyOf ?? schema.oneOf).map((member) => render(member, level)))
  }
  if (schema.type === "array") return `Array<${render(schema.items, level)}>`
  if (schema.type === "object") {
    const props = Object.entries(schema.properties ?? {}).flatMap(([key, field]) => {
      const optional = schema.required?.includes(key) ? "" : "?"
      const declaration = `${JSON.stringify(key)}${optional}: ${render(field, level + 1)}`
      return field.description ? [`/** ${field.description} */`, declaration] : [declaration]
    })
    if (schema.additionalProperties && props.length === 0) {
      return `Record<string, ${render(schema.additionalProperties, level)}>`
    }
    if (schema.additionalProperties) {
      props.push(`[key: string]: ${render(schema.additionalProperties, level + 1)}`)
    }
    if (props.length === 0) return "Record<string, never>"
    const indent = "  ".repeat(level)
    return `{\n${props.map((prop) => `${indent}  ${prop}\n`).join("")}${indent}}`
  }
  if (schema.type in primitives) return primitives[schema.type]
  if (!Object.keys(schema).some((key) => !["title", "description", "default"].includes(key))) {
    return "unknown"
  }
  throw new Error(`Unsupported OpenAPI schema: ${JSON.stringify(schema)}`)
}

const routes = endpoints.map((path) => {
  const schema = openapi.paths[`/api${path}`].get.responses["200"].content["application/json"].schema
  if (!schema.$ref) throw new Error(`Missing OpenAPI response model for ${path}`)
  return `  ${JSON.stringify(path)}: ${render(schema)}`
})

const models = []
// Set iteration includes references discovered while rendering child schemas.
for (const name of references) models.push([name, render(schemas[name])])
models.sort(([left], [right]) => left.localeCompare(right, "en"))
const source = [
  "// Generated from FastAPI OpenAPI. Run npm run api:types to regenerate.",
  ...models.map(([name, type]) => `export type ${name} = ${type}`),
  `export interface DashboardResponses {\n${routes.join("\n")}\n}`,
  "// Presentation fixtures and synthetic errors can omit the additive evidence fields.",
  'type OptionalEvidence<T, Keys extends keyof T> = Omit<T, Keys> & Partial<Pick<T, Keys>>',
  'export type SectionItem = OptionalEvidence<SectionEvidence, "fields" | "chart_fields" | "scheme_screen" | "appraisal" | "reach_status">',
  'export type ReachResponse = OptionalEvidence<ReachResult, "status">',
].join("\n\n") + "\n"

if (process.argv.includes("--check")) {
  if (readFileSync(destination, "utf8") !== source) {
    throw new Error("API types are stale. Run npm run api:types.")
  }
} else {
  writeFileSync(destination, source)
}
