export function needsFileSession(source: string): boolean {
  return !/^(?:[a-z][a-z\d+.-]*:|[/\\]|~[/\\])/i.test(source)
}

export function matchesSessionFileTab<T extends { sessionId?: null | string; target: { kind: string; source: string } }>(
  tab: T,
  source: string,
  owner: null | string,
  currentSessionId: (id?: null | string) => null | string
): boolean {
  return (!(needsFileSession(source) || needsFileSession(tab.target.source)) || currentSessionId(tab.sessionId) === owner)
}

export function findPreviewTabForSource<T extends { sessionId?: null | string; target: { kind: string; source: string } }>(
  tabs: readonly T[],
  source: string,
  owner: null | string,
  currentSessionId: (id?: null | string) => null | string
): T | undefined {
  return tabs.find(tab =>
    tab.target.source === source &&
    (tab.target.kind !== 'file' || !needsFileSession(source) || currentSessionId(tab.sessionId) === owner)
  )
}

export function previewTabMatchesMissing<T extends { id: string; target: { kind: string; missing?: boolean; path?: string; url: string } }>(
  tab: T,
  tabIdOrUrl: string,
  key: string,
  onlyTab: boolean,
  canonicalFileKey: (target: { path?: string; url: string }) => string
): boolean {
  return (
    tab.target.kind === 'file' &&
    !tab.target.missing &&
    (tab.id === tabIdOrUrl ||
      (!onlyTab && (tab.target.url === tabIdOrUrl || canonicalFileKey(tab.target) === key)))
  )
}
