export function PackVerification({ scope }: { scope?: string }) {
  return <p className="text-sm text-muted-foreground">
    <span className="font-semibold">Verification pending</span>{scope ? ` · ${scope}. ` : '. '}An independent verification report has yet to be linked to this pack and scope.
  </p>
}
