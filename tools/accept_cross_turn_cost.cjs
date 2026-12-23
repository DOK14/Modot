// One fixed patch and two real checks across two owned task processes.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
module.exports=async({request,wait,out,passed,setFixture})=>{
 const post=async(route,body)=>{const r=await request(route,body);assert.equal(r.status,200,JSON.stringify(r.body));return r.body;};
 const get=async route=>(await request(route)).body;
 const root=path.join(out,'cross-turn');fs.mkdirSync(root);
 fs.writeFileSync(path.join(root,'calc.py'),'# USER_NOTE\ndef add(a,b):\n    return a-b\n');
 for(const args of [['init','-b','agent/cross-turn'],['add','.'],['-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','baseline']])execFileSync(process.env.HARNESS_GIT,args,{cwd:root,windowsHide:true});
 const project=await post('/api/v2/projects',{name:'固定跨轮准备对照'});
 const resource=await post(`/api/v2/projects/${project.id}/resources`,{kind:'code',path:root});
 await post(`/api/v2/projects/${project.id}/resources/${resource.id}/permission`,{permission:'read',write:true,execute:true,confirm:true});
 const thread=await post('/api/v2/conversations/threads',{projectId:project.id,title:'跨轮固定补丁'});
 const route='/api/v2/conversations/threads/'+thread.id;
 await post(route+'/scope',{projectId:project.id,resourceIds:[resource.id]});
 const cfg=await get(route+'/execution');await post(route+'/execution',{expectedRevision:cfg.next.revision,crew:'l0',charter:'off',modelCalls:0,maxTurns:0,contextLimit:307200});
 let round=0,step=0;const faults=[],checks=[],turns=[];
 setFixture((body,res,tool)=>{
  const send=(name,args)=>tool(res,name,args);
  const say=text=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta:{content:text},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');};
  try{
   const last=[...body.messages].reverse().find(m=>m.role==='tool'),v=last?JSON.parse(last.content):{};
   if(round===1&&step===0){step++;send('inspect_code',{resource_id:resource.id,relative_path:'calc.py'});}
   else if(round===1&&step===1){step++;send('edit_project_file',{resource_id:resource.id,relative_path:'calc.py',expected_revision:v.revision,old_text:'return a-b',new_text:'return a+b'});}
   else if(step++===(round===1?2:0))send('run_project_check',{resource_id:resource.id,
    argv:['python','-c',round===1?'from calc import add; assert add(3,1)==4; print("FIRST_OK")':'from calc import add; assert add(7,2)==9; print("SECOND_OK")'],timeout:30});
   else{assert.equal(v.verification?.status,'passed',JSON.stringify(v));checks.push(v);say('固定补丁与当前检查通过。');}
  }catch(e){faults.push(e.stack);say('专项失败，保留现场。');}
  return true;
 });
 try{
  for(round=1;round<=2;round++){
   step=0;const started=Date.now();await post(route+'/send',{text:round===1?'修好加法并保留用户备注，实际检查后交付。':'继续上一任务：在当前版本补查另一组输入，不重新修改。'});
   await wait(`window.workbench.request({path:${JSON.stringify(route+'/progress')}}).then(r=>!r.body.runtime.active&&!['starting','running'].includes(r.body.runtime.state))`,90000);
   const p=await get(route+'/progress');assert.equal(p.runtime.state,'completed',JSON.stringify(p));assert.deepEqual(faults,[]);
   turns.push({round,wallMs:Date.now()-started});
  }
  assert.equal(fs.readFileSync(path.join(root,'calc.py'),'utf8'),'# USER_NOTE\ndef add(a,b):\n    return a+b\n');
  fs.writeFileSync(path.join(out,'cross-turn-cost.json'),JSON.stringify({thread:thread.id,turns,checks},null,2));
  passed.push('Same fixed patch, separate processes, both actual checks passed');
 }finally{setFixture(null);}
};
