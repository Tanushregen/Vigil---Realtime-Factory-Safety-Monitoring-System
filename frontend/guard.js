// go2rtc has no sign-in of its own: its API shows camera addresses with their passwords
// and can add streams that run commands. Through this web server only the few requests
// the app makes are let through, and only for a signed-in user.
const PATHS = new Set([
  '/go2rtc/stream.html',
  '/go2rtc/video-stream.js',
  '/go2rtc/video-rtc.js',
  '/go2rtc/api/ws',
  '/go2rtc/api/frame.jpeg',
])
const PARAMS = new Set(['src', 'mode', 't', 'media'])
const NEEDS_CAMERA = new Set(['/go2rtc/api/ws', '/go2rtc/api/frame.jpeg'])

// the request's address if it is one the app makes, otherwise null
export function allowedUrl(raw, method) {
  if (method !== 'GET' && method !== 'HEAD') return null
  let url
  try {
    url = new URL(raw, 'http://vigil')        // also resolves "..", encoded or not
  } catch {
    return null
  }
  if (!PATHS.has(url.pathname)) return null
  if ([...url.searchParams.keys()].some(key => !PARAMS.has(key))) return null
  const sources = url.searchParams.getAll('src')
  if (NEEDS_CAMERA.has(url.pathname) && sources.length !== 1) return null
  if (sources.some(source => !/^cam\d+(_main)?$/.test(source))) return null
  return url.pathname + url.search
}

async function signedIn(api, request) {
  const cookie = request.headers.cookie
  if (!cookie) return false
  try {
    const response = await fetch(`${api}/api/auth/me`, { headers: { cookie } })
    return response.ok
  } catch {
    return false
  }
}

const isGo2rtc = raw => (raw || '').toLowerCase().startsWith('/go2rtc')

export default function guard(api) {
  function install(server) {
    server.middlewares.use(async (request, response, next) => {
      if (!isGo2rtc(request.url)) return next()
      const url = allowedUrl(request.url, request.method)
      if (!url || !(await signedIn(api, request))) {
        response.statusCode = url ? 401 : 403
        return response.end()
      }
      request.url = url
      next()
    })

    // the live player's WebSocket does not pass through the middlewares
    const emit = server.httpServer.emit.bind(server.httpServer)
    server.httpServer.emit = (event, ...args) => {
      const [request, socket] = args
      if (event !== 'upgrade' || !isGo2rtc(request.url)) return emit(event, ...args)
      const url = allowedUrl(request.url, 'GET')
      signedIn(api, request).then(ok => {
        if (!url || !ok) return socket.destroy()
        request.url = url
        emit(event, ...args)
      })
      return true
    }
  }

  return { name: 'vigil-guard', configureServer: install, configurePreviewServer: install }
}

// Behind an HTTPS tunnel the page's origin is not one the backend knows. A request whose
// Origin is this very server is same-origin: present it as such. Others stay refused.
export function sameOrigin(proxy) {
  proxy.on('proxyReq', (proxyRequest, request) => {
    const { origin, host } = request.headers
    if (!origin || !host) return
    try {
      if (new URL(origin).host === host) proxyRequest.setHeader('origin', 'http://localhost:5173')
    } catch {
      // not an address: the backend refuses it
    }
  })
}
