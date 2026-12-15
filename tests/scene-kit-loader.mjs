// Offline Node import-map equivalent; browser production imports stay unchanged.
import {pathToFileURL} from 'node:url';
import {resolve as pathResolve} from 'node:path';
export async function resolve(specifier,context,nextResolve){
  if(specifier==='three')return {url:pathToFileURL(pathResolve('ibhics/manager/static/vendor/three/three.module.min.js')).href,shortCircuit:true};
  return nextResolve(specifier,context);
}
export async function load(url,context,nextLoad){
  if(url.includes('/ibhics/manager/static/')&&url.endsWith('.js'))return nextLoad(url,{...context,format:'module'});
  return nextLoad(url,context);
}
