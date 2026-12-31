const {app,BrowserWindow} = require('electron');
const {start}=require('../server.cjs');
let server,origin;
function openWindow(){const win=new BrowserWindow({width:1440,height:900,minWidth:390,minHeight:560,title:'BananLoop',backgroundColor:'#252536',autoHideMenuBar:true,webPreferences:{contextIsolation:true,nodeIntegration:false,sandbox:true}});win.webContents.setWindowOpenHandler(()=>({action:'deny'}));win.webContents.on('will-navigate',(e,url)=>{if(new URL(url).origin!==origin)e.preventDefault()});win.loadURL(origin);}
app.whenReady().then(async()=>{({server,origin}=await start({built:true}));openWindow();app.on('activate',()=>{if(!BrowserWindow.getAllWindows().length)openWindow()})}).catch(e=>{console.error(e);app.quit()});app.on('before-quit',()=>server?.close());app.on('window-all-closed',()=>{if(process.platform!=='darwin')app.quit()});
