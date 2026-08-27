export function setAssetSelection(current, assetId, shouldSelect) {
  const next = new Set(current);
  if (shouldSelect) next.add(Number(assetId));
  else next.delete(Number(assetId));
  return next;
}
