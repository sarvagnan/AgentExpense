// An expected refusal belongs to one exact intercepted URL and status. Others remain errors.
const injected = new WeakMap();
export function expectInjectedHttp(page, url, status) {
  let urls = injected.get(page);
  if (!urls) injected.set(page, (urls = new Map()));
  const key = url + " " + status;
  urls.set(key, (urls.get(key) || 0) + 1);
}
export function consumeInjected422(page, message) {
  const status =
    /^Failed to load resource: the server responded with a status of (\d{3}) \([^)]+\)$/.exec(
      message.text(),
    )?.[1];
  if (!status) return false;
  const urls = injected.get(page),
    url = message.location().url + " " + status,
    count = urls?.get(url) || 0;
  if (!count) return false;
  if (count === 1) urls.delete(url);
  else urls.set(url, count - 1);
  return true;
}
