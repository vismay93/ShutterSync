export function syncSourceForHostAccess(hostAccess) {
  if (hostAccess === true) return 'local';
  if (hostAccess === false) return 'device';
  return null;
}
