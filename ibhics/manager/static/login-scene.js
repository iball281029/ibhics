/* Public illustration only: no infrastructure data is fetched before sign-in. */
import {THREE,createScene,dataCore,panelTower,circuitFloor,circuitSky,mirrored,energyTube,floor} from './scene-kit.js';

export function buildLoginScene(){
  const group=new THREE.Group(),solid=new THREE.Group();
  group.add(circuitFloor());
  const sky=circuitSky();sky.position.set(0,2.5,-4.6);group.add(sky);
  solid.add(dataCore({emblem:true}));
  const panels=[['Compute','Virtual machines','compute',-3.05,-.9],['Storage','One shared pool','storage',3.05,-.9],['Network','One fabric','network',-4.75,-.1],['Protection','Backup and recovery','protection',4.75,-.1]];
  for(const [name,status,kind,x,z] of panels){
    const tower=panelTower({name,status,kind,width:1.4,height:2.7});tower.position.set(x,0,z);tower.rotation.y=-Math.sign(x)*.16;solid.add(tower);
    group.add(energyTube([[Math.sign(x)*1.9,.035,0],[x*.75,.035,z+.5],[x,.035,z+.5]],{color:0x52e4ff,radius:.023}));
  }
  group.add(solid);
  const reflection=mirrored(solid);reflection.name='reflection';group.add(reflection);
  const ground=floor();ground.position.y=-.34;group.add(ground);
  return group;
}
function background(theme){
  const canvas=document.createElement('canvas');canvas.width=512;canvas.height=512;
  const c=canvas.getContext('2d'),gradient=c.createRadialGradient(200,230,0,256,256,360);
  gradient.addColorStop(0,theme==='light'?'#dcebf6':'#15304f');gradient.addColorStop(1,theme==='light'?'#edf4fa':'#0a1322');
  c.fillStyle=gradient;c.fillRect(0,0,512,512);
  const texture=new THREE.CanvasTexture(canvas);texture.colorSpace=THREE.SRGBColorSpace;return texture;
}
function mount(){
  const stage=document.querySelector('.login-scene'),focus=document.querySelector('.login-focus');
  if(!stage||!focus)return;
  let kit;
  const fallback=()=>{stage.classList.remove('is-ready');document.body.classList.remove('has-login-scene');kit?.dispose();kit=null;};
  try{
    kit=createScene(stage,{focus,background,view:{target:1.45,height:5.9,width:12.5,azimuth:0,elevation:.2},onReady:()=>{stage.classList.add('is-ready');document.body.classList.add('has-login-scene');},onError:fallback});
    kit.scene.add(buildLoginScene());kit.refreshTheme();kit.request();
    window.addEventListener('pagehide',()=>kit?.dispose(),{once:true});
  }catch{fallback();}
}
if(typeof document!=='undefined')mount();
