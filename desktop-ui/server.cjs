// Local-only, fixed upstream proxy. No shell, external services or arbitrary forwarding.
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const { URL } = require('node:url');
const upstream = new URL(process.env.BANANLOOP_API_URL || 'http://127.0.0.1:8765');
if (upstream.protocol !== 'http:' || upstream.hostname !== '127.0.0.1' || !upstream.port || upstream.pathname !== '/' || upstream.search || upstream.hash || upstream.username || upstream.password) throw Error('BANANLOOP_API_URL must be http://127.0.0.1:PORT');
const port = Number(process.env.BANANLOOP_UI_PORT || '5173');
if(!Number.isInteger(port)||port<1024||port>65535||port===Number(upstream.port))throw Error('Invalid UI port');
const origin = 'http://127.0.0.1:'+port;
const getRoutes = /^\/v1\/(?:campaigns(?:\/[^/]+\/(?:snapshot|view|events))?|studio\/(?:info|launch\/status)|providers\/codex\/status)$/;
const postRoutes = /^\/v1\/(?:studio\/(?:discuss|launch|launch\/confirm)|campaigns\/[^/]+\/commands\/stop)$/;
function makeServer({root=__dirname, built=false}={}){
 const server=http.createServer((req,res)=>{
  const fail=(status,error)=>{if(res.headersSent){res.destroy();return;}res.writeHead(status,{'Content-Type':'application/json','Cache-Control':'no-store','X-Content-Type-Options':'nosniff'});res.end(JSON.stringify({error}))};
  if(req.headers.host!=='127.0.0.1:'+port)return fail(421,'invalid_host');
  if(req.headers.origin&&req.headers.origin!==origin)return fail(403,'invalid_origin');
  if(req.headers['sec-fetch-site']&& !['same-origin','none'].includes(req.headers['sec-fetch-site']))return fail(403,'cross_site');
  let u;try{u=new URL(req.url,origin)}catch{return fail(400,'invalid_url')};
  if(u.origin!==origin)return fail(403,'invalid_target');
  if(u.pathname.startsWith('/api/')){
   const target=u.pathname.slice(4),method=req.method;
   if(!(method==='GET'&&getRoutes.test(target)||method==='POST'&&postRoutes.test(target)))return fail(404,'route_not_allowed');
   if(method==='POST'&&(req.headers.origin!==origin||req.headers['x-bananloop-csrf']!=='1'||req.headers['content-type']?.split(';')[0]!=='application/json'))return fail(403,'invalid_csrf_or_content_type');
   const chunks=[];let size=0;req.on('data',c=>{size+=c.length;if(size>256*1024){fail(413,'request_too_large');req.destroy()}else chunks.push(c)});req.on('end',()=>{
    const body=Buffer.concat(chunks),headers={Host:upstream.host,Accept:'application/json'};
    if(req.headers.authorization)headers.Authorization=req.headers.authorization;
    if(method==='POST'){headers.Origin=upstream.origin;headers['X-BananLoop-CSRF']='1';headers['Content-Type']='application/json';headers['Content-Length']=body.length;if(req.headers['idempotency-key'])headers['Idempotency-Key']=req.headers['idempotency-key']}
    const p=http.request({hostname:upstream.hostname,port:upstream.port,path:target+u.search,method,headers},up=>{res.writeHead(up.statusCode,{'Content-Type':'application/json; charset=utf-8','Cache-Control':'no-store','X-Content-Type-Options':'nosniff','Cross-Origin-Resource-Policy':'same-origin'});up.pipe(res)});
    p.on('error',()=>fail(502,'local_api_unavailable'));p.setTimeout(method==='GET'?10000:180000,()=>p.destroy(Error('timeout')));res.on('close',()=>p.destroy());p.end(body);
   });return;
  }
  if(req.method!=='GET')return fail(405,'method_not_allowed');
  let file;if(!built){if(u.pathname!=='/'&&u.pathname!=='/preview.html')return fail(404,'not_found');file=path.join(root,'preview.html')}else{const name=u.pathname==='/'?'index.html':u.pathname.slice(1);if(!/^(?:index\.html|assets\/[a-zA-Z0-9._-]+)$/.test(name))return fail(404,'not_found');file=path.join(root,'dist',name)}
  fs.readFile(file,(err,bytes)=>{if(err)return fail(404,'frontend_missing');let type=file.endsWith('.js')?'text/javascript':file.endsWith('.css')?'text/css':'text/html';res.writeHead(200,{'Content-Type':type+'; charset=utf-8','Cache-Control':'no-store','X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer','Content-Security-Policy':"default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"});res.end(bytes)})
 });return server;
}
function start(opts={}){return new Promise((resolve,reject)=>{const s=makeServer(opts);s.once('error',reject);s.listen(port,'127.0.0.1',()=>resolve({server:s,origin}));})}
if(require.main===module)start().then(({origin})=>console.log('BananLoop UI: '+origin+' (API: '+upstream.origin+')')).catch(e=>{console.error(e.message);process.exitCode=1});
module.exports={start};
