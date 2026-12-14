"use client";
import {useEffect,useState} from "react";
type Props={company:string;role:string;api:(path:string,init?:RequestInit,tok?:string)=>Promise<any>};
type Agent={id:number;name:string;purpose:string;is_enabled:boolean;allowed_tools:string[]};
type Execution={id:number;agent_id:number;goal:string;status:string;result:any;error_message:string;created_at:string|null;finished_at:string|null};
const statusLabel:Record<string,string>={completed:"مكتمل",running:"قيد التنفيذ",queued:"في الانتظار",failed:"فشل"};
export default function AgentConsole({company,role,api}:Props){
 const [agents,setAgents]=useState<Agent[]>([]),[runs,setRuns]=useState<Execution[]>([]),[agentId,setAgentId]=useState(""),[goal,setGoal]=useState(""),[busy,setBusy]=useState(false),[error,setError]=useState(""),[message,setMessage]=useState("");
 async function refresh(){try{const [a,e]=await Promise.all([api(`/api/companies/${company}/agents`),api(`/api/companies/${company}/agent-executions?limit=20&offset=0`)]);setAgents(a);setRuns(e.items||[]);if(!agentId&&a.length)setAgentId(String(a[0].id));}catch(err){setError(err instanceof Error?err.message:"تعذر تحميل بيانات الوكلاء");}}
 useEffect(()=>{refresh();},[company]);
 async function run(e:React.FormEvent){e.preventDefault();setBusy(true);setError("");setMessage("");try{const result=await api(`/api/companies/${company}/agents/${agentId}/run`,{method:"POST",body:JSON.stringify({goal})});setMessage(`اكتمل التشغيل #${result.execution_id} وأُنشئت ${result.created_tasks?.length||0} مهمة. المصدر: ${result.source==="openai"?"نموذج الذكاء الاصطناعي":"الخطة المحلية الاحتياطية"}.`);setGoal("");await refresh();}catch(err){setError(err instanceof Error?err.message:"فشل تشغيل الوكيل");await refresh();}finally{setBusy(false)}}
 const canRun=["owner","admin","manager","operator"].includes(role);
 return <section className="card"><h2>مركز الوكلاء الذكيين</h2><p className="muted">شغّل وكيلًا لتحويل الهدف إلى مهام قابلة للمراجعة. لا ينفّذ هذا الإصدار إجراءات خارج النظام.</p>
 {canRun&&<form onSubmit={run} className="grid"><label>الوكيل<select required value={agentId} onChange={e=>setAgentId(e.target.value)}>{agents.filter(a=>a.is_enabled).map(a=><option key={a.id} value={a.id}>{a.name} — {a.purpose}</option>)}</select></label><label>الهدف<textarea required minLength={5} maxLength={3000} value={goal} onChange={e=>setGoal(e.target.value)} placeholder="مثال: إطلاق صفحة هبوط لخدمة أتمتة الشركات خلال أسبوع"/></label><button disabled={busy||!agentId}>{busy?"جارٍ تشغيل الوكيل…":"تشغيل الوكيل وإنشاء المهام"}</button></form>}
 <div className="row"><button type="button" onClick={refresh} disabled={busy}>تحديث سجل التنفيذ</button></div>{message&&<p className="success">{message}</p>}{error&&<p className="error">{error}</p>}
 <h3>آخر عمليات التنفيذ</h3>{runs.length===0?<p className="muted">لا توجد عمليات مسجلة بعد.</p>:runs.map(r=><article className="task" key={r.id}><div className="row"><strong>#{r.id} · {statusLabel[r.status]||r.status}</strong><small>{r.created_at?new Date(r.created_at).toLocaleString("ar"):""}</small></div><p>{r.goal}</p>{r.error_message&&<p className="error">{r.error_message}</p>}{r.result?.created_tasks&&<details><summary>عرض المهام المنشأة ({r.result.created_tasks.length})</summary><ul>{r.result.created_tasks.map((t:any)=><li key={t.id}>{t.title} — {t.priority}</li>)}</ul></details>}</article>)}
 </section>;
}
