export function mergeSections(currentSections, incomingSections, maximumAssets, reset = false) {
  const sections = reset ? [] : currentSections.map(section => ({ ...section, assets: [...section.assets] }));
  const known = new Set(sections.flatMap(section => section.assets.map(asset => Number(asset.id))));
  for (const incoming of incomingSections) {
    const assets = incoming.assets.filter(asset => !known.has(Number(asset.id)) && known.add(Number(asset.id)));
    if (!assets.length) continue;
    const existing = sections.find(section => section.id === incoming.id);
    if (existing) existing.assets.push(...assets);
    else sections.push({ ...incoming, assets: [...assets] });
  }
  let overflow = Math.max(0, sections.reduce((total, section) => total + section.assets.length, 0) - maximumAssets);
  const removedAssetIds = [];
  while (overflow && sections.length) {
    const count = Math.min(overflow, sections[0].assets.length);
    removedAssetIds.push(...sections[0].assets.splice(0, count).map(asset => Number(asset.id)));
    overflow -= count;
    if (!sections[0].assets.length) sections.shift();
  }
  return { sections, removedAssetIds, trimmedCount: removedAssetIds.length };
}
