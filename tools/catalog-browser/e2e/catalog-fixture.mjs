import {readFile} from 'node:fs/promises';
export const example=name=>readFile(new URL(`../../catalog-contract/examples/${name}.yaml`,import.meta.url),'utf8');
const RAW='https://raw.githubusercontent.com/mareklangiewicz/AM/main-marek/catalog/';

// The live reader against controlled raw main-marek/catalog/ files: real browser fetch and DOM.
export async function catalog(page,{source}={}){
 const requests=[];let healthy=true;
 await page.route(RAW+'**',async r=>{
  const path=r.request().url().slice(RAW.length);
  requests.push(path);
  if(path==='repositories/example.yaml'&&source&&await source(r))return;
  const name={'apps.yaml':'apps','repositories/example.yaml':'repository','status/runs.yaml':'runs','status/statistics.yaml':'statistics'}[path];
  if(!name||(!healthy&&path.startsWith('status/')))return r.fulfill({status:503,body:'No fixture'});
  await r.fulfill({contentType:'text/plain',body:await example(name)});
 });
 return {requests,failHealth:()=>{healthy=false;}};
}
