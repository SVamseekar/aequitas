import { useId, useState } from 'react'

// A sentence ends at . ! or ? before a capital letter. "St." and "Ste." are place-name prefixes.
const SENTENCE_BREAK = /(?<=[.!?])(?<!\bSte?\.)\s+(?=\p{Lu})/u

/** A null reason; long ones show the first sentence and a toggle. Phrasing content only, so it is valid inside <p>. */
export function NullReason({ reason }: { reason: string }) {
  const [open, setOpen] = useState(false)
  const id = useId()
  const sentences = reason.trim().split(SENTENCE_BREAK)
  const rest = sentences.length - 1
  if (rest === 0 || (reason.length <= 280 && sentences.length <= 3)) return <>{reason}</>

  return <>
    <span className="print:hidden">
      {open ? <span id={id} className="break-words">{reason}</span> : sentences[0]}{' '}
      <button
        type="button" className="app-text-link cursor-pointer" aria-expanded={open} aria-controls={open ? id : undefined}
        onClick={() => setOpen(value => !value)}
      >
        {open ? 'Show less' : `+${rest} more ${rest === 1 ? 'reason' : 'reasons'}`}
        {!open && <span className="sr-only">, show the full explanation</span>}
      </button>
    </span>
    {/* Print and PDF get the full text. */}
    <span className="hidden print:inline">{reason}</span>
  </>
}
