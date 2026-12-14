"use client";
import { useEffect, useState } from "react";
import BusinessModules from "./business-modules";
import AgentConsole from "./agent-console";
const API = process.env.NEXT_PUBLIC_API_URL || "http://127.0.0.1:8000";
type Task = {id:number;title:string;description:string;status:string;priority:string;created_by:number;assigned_to:number|null;due_at:string|null};
type Stats = {tasks_total:number;tasks_pending:number;tasks_approved:number;tasks_rejected:number;agents_total:number;customers_total?:number;projects_total?:number;products_total?:number;finance_by_currency?:Record<string,{income_minor:number;expense_minor:number}>};
type Company = {id:number;name:string;role:string};
const statusAr:Record<string,string>={pending:"بانتظار المراجعة",approved:"معتمدة",rejected:"مرفوضة",in_progress:"قيد التنفيذ",completed:"مكتملة"};
const priorityAr:Record<string,string>={low:"منخفضة",medium:"متوسطة",high:"عالية",urgent:"عاجلة"};
export default function Home(){
 const [activeSection,setActiveSection]=useState("dashboard"); const [email,setEmail]=useState(""); const [password,setPassword]=useState(""); const [token,setToken]=useState(""); const [authMode,setAuthMode]=useState<"login"|"reset">("login");
 const [company,setCompany]=useState("1"); const [companies,setCompanies]=useState<Company[]>([]); const [userId,setUserId]=useState(0); const [role,setRole]=useState("");
 const [tasks,setTasks]=useState<Task[]>([]); const [taskTotal,setTaskTotal]=useState(0); const [taskOffset,setTaskOffset]=useState(0); const taskPageSize=50; const [taskComments,setTaskComments]=useState<Record<number,any[]>>({}); const [executionHistory,setExecutionHistory]=useState<any[]|null>(null); const [selectedTasks,setSelectedTasks]=useState<number[]>([]); const [stats,setStats]=useState<Stats|null>(null); const [taskFilter,setTaskFilter]=useState("all"); const [taskSearch,setTaskSearch]=useState(""); const [title,setTitle]=useState(""); const [description,setDescription]=useState(""); const [goal,setGoal]=useState("");
 const [busy,setBusy]=useState(false); const [message,setMessage]=useState(""); const [error,setError]=useState(""); const [ceoBriefing,setCeoBriefing]=useState<any|null>(null);
 async function api(path:string, init:RequestInit={}, tok=token){
  const r=await fetch(API+path,{...init,headers:{...(init.body?{"Content-Type":"application/json"}:{}),Authorization:`Bearer ${tok}`,...(init.headers||{})}});
  const d=await r.json().catch(()=>({}));
  if(r.status===401){setToken("");setStats(null);setTasks([]);setTaskTotal(0);throw new Error("انتهت صلاحية الجلسة. سجّل الدخول مجددًا.");}
  if(!r.ok) throw new Error(d.detail||"فشل الطلب"); return d;
 }
 async function load(tok=token,cid=company,offset=taskOffset,filters:{status?:string;search?:string}={}){
  const params=new URLSearchParams({limit:String(taskPageSize),offset:String(offset)});
  const status=filters.status??taskFilter; const search=filters.search??taskSearch;
  if(status && status!=="all")params.set("status",status);
  if(search.trim())params.set("search",search.trim());
  const [a,b]=await Promise.all([api(`/api/companies/${cid}/dashboard`,{},tok),api(`/api/companies/${cid}/tasks?${params.toString()}`,{},tok)]);
  setStats(a);setTasks(b.items||[]);setTaskTotal(Number(b.total??(b.items||[]).length));setTaskOffset(offset);
 }
 useEffect(()=>{let savedToken="",savedCompany="";try{savedToken=sessionStorage.getItem("abos_token")||"";savedCompany=sessionStorage.getItem("abos_company")||"";}catch{}if(!savedToken||!savedCompany)return;let cancelled=false;(async()=>{try{const me=await api("/api/me",{},savedToken);if(cancelled)return;const list:Company[]=me.companies||[];const selected=list.find(c=>String(c.id)===savedCompany)||list[0];if(!selected){sessionStorage.removeItem("abos_token");return;}const cid=String(selected.id);setToken(savedToken);setUserId(me.id);setCompanies(list);setCompany(cid);setRole(selected.role);try{sessionStorage.setItem("abos_company",cid);sessionStorage.setItem("abos_role",selected.role);}catch{}await load(savedToken,cid,0);}catch{try{sessionStorage.removeItem("abos_token");sessionStorage.removeItem("abos_company");sessionStorage.removeItem("abos_role");}catch{}}})();return()=>{cancelled=true;};},[]);
 async function applyTaskFilters(){
  setBusy(true);setError("");setSelectedTasks([]);
  try{await load(token,company,0,{status:taskFilter,search:taskSearch});}
  catch(e){setError(e instanceof Error?e.message:"تعذر تطبيق تصفية المهام");}
  finally{setBusy(false);}
 }
 async function changeTaskPage(offset:number){
  if(offset<0||offset>=taskTotal&&taskTotal>0)return;
  setBusy(true);setError("");
  try{setSelectedTasks([]);await load(token,company,offset);}
  catch(e){setError(e instanceof Error?e.message:"تعذر تحميل صفحة المهام");}
  finally{setBusy(false);}
 }
 async function login(e:React.FormEvent){
  e.preventDefault();setBusy(true);setError("");setMessage("");
  try{const body=new URLSearchParams({username:email,password});const r=await fetch(`${API}/api/auth/login`,{method:"POST",headers:{"Content-Type":"application/x-www-form-urlencoded"},body});const d=await r.json();if(!r.ok)throw new Error(d.detail||"فشل الدخول");
   const tok=d.access_token; const me=await api("/api/me",{},tok); if(!me.companies?.length)throw new Error("لا يوجد حسابك ضمن أي شركة");
   setToken(tok);setUserId(me.id);setCompanies(me.companies);const selected=String(me.companies[0].id);setCompany(selected);setRole(me.companies[0].role);try{sessionStorage.setItem("abos_token",tok);sessionStorage.setItem("abos_company",selected);sessionStorage.setItem("abos_role",me.companies[0].role);}catch{}await load(tok,selected);setMessage("تم تسجيل الدخول بنجاح");
  }catch(e){setError(e instanceof Error?e.message:"حدث خطأ");}finally{setBusy(false);}
 }
 async function switchCompany(cid:string){setCompany(cid);const c=companies.find(x=>String(x.id)===cid);setRole(c?.role||"");try{sessionStorage.setItem("abos_company",cid);sessionStorage.setItem("abos_role",c?.role||"");}catch{}setTaskOffset(0);setSelectedTasks([]);try{await load(token,cid,0);}catch(e){setError(e instanceof Error?e.message:"تعذر تحميل الشركة");}}
 async function submit(e:React.FormEvent, kind:"task"|"plan"){
  e.preventDefault();setBusy(true);setError("");setMessage("");
  try{if(kind==="task"){await api(`/api/companies/${company}/tasks`,{method:"POST",body:JSON.stringify({title,description,priority:"medium"})});setTitle("");setDescription("");setMessage("تمت إضافة المهمة");}
   else{const d=await api(`/api/companies/${company}/planning/generate`,{method:"POST",body:JSON.stringify({goal})});setGoal("");setMessage(`تم إنشاء ${d.tasks.length} مهام. مصدر التخطيط: ${d.source==="openai"?"الذكاء الاصطناعي":"الخطة المحلية الاحتياطية"}`);} await load();
  }catch(e){setError(e instanceof Error?e.message:"حدث خطأ");}finally{setBusy(false);}
 }
 async function startSelectedTasks(){
  if(!selectedTasks.length){setError("حدد مهمة واحدة على الأقل");return;}
  setBusy(true);setError("");setMessage("");
  try{
   const result=await api(`/api/companies/${company}/tasks/start-bulk`,{method:"POST",body:JSON.stringify({task_ids:selectedTasks})});
   setSelectedTasks([]);await load();setMessage(`تم نقل ${result.count} مهمة إلى حالة «قيد التنفيذ». هذا لا يعني أن العمل المطلوب نُفّذ تلقائيًا.`);
  }catch(e){setError(e instanceof Error?e.message:"تعذر بدء المهام");}finally{setBusy(false);}
 }
 async function exportSelectedTaskOutputs(){
  if(!selectedTasks.length){setError("حدد مهمة واحدة على الأقل");return;}
  setBusy(true);setError("");setMessage("");
  try{
   const response=await fetch(`${API}/api/companies/${company}/tasks/export-bulk`,{method:"POST",headers:{"Content-Type":"application/json",Authorization:`Bearer ${token}`},body:JSON.stringify({task_ids:selectedTasks})});
   if(!response.ok){const d=await response.json().catch(()=>({}));throw new Error(typeof d.detail==="string"?d.detail:"تعذر تصدير مخرجات المهام المحددة");}
   const blob=await response.blob();const url=URL.createObjectURL(blob);const a=document.createElement("a");a.href=url;a.download=`task-outputs-company-${company}.zip`;document.body.appendChild(a);a.click();a.remove();URL.revokeObjectURL(url);setMessage(`تم تصدير مخرجات ${selectedTasks.length} مهمة في ملف ZIP.`);
  }catch(e){setError(e instanceof Error?e.message:"تعذر تصدير المخرجات");}finally{setBusy(false);}
 }
 async function showLifecycleSummary(){
  if(!selectedTasks.length)return;setBusy(true);setError("");
  try{const result=await api(`/api/companies/${company}/tasks/lifecycle-summary`,{method:"POST",body:JSON.stringify({task_ids:selectedTasks})});
   const lines=(result.items||[]).map((item:any)=>item.found?`#${item.task_id} — ${item.title}\nالحالة: ${statusAr[item.task_status]||item.task_status}\nالتصنيف: ${item.lifecycle}\nأحداث مسجلة: ${item.audit_event_count}\n${item.meaning}\nآخر حدث: ${item.latest_event?.action||"لا يوجد"}`:`#${item.task_id} — ${item.message}`);
   window.alert(`${result.message||"ملخص دورة حياة المهام"}\n\n${lines.join("\n\n")}`);
  }catch(e){setError(e instanceof Error?e.message:"تعذر إنشاء ملخص دورة حياة المهام");}finally{setBusy(false);}
 }

 async function loadCeoBriefing(){
  setBusy(true);setError("");
  try{const result=await api(`/api/companies/${company}/ai-ceo/briefing`);setCeoBriefing(result);setMessage("تم تحديث موجز AI CEO من بيانات الشركة المحفوظة. التوصيات للقراءة فقط ولا تنفذ إجراءات تلقائيًا.");}
  catch(e){setError(e instanceof Error?e.message:"تعذر تحميل موجز AI CEO");}finally{setBusy(false);}
 }
 async function loadExecutionHistory(){
  setError("");
  try{const result=await api(`/api/companies/${company}/tasks/execution-history?limit=100`);setExecutionHistory(result.items||[]);}
  catch(e){setError(e instanceof Error?e.message:"تعذر تحميل سجل التنفيذ");}
 }
 async function loadTaskComments(id:number){
  setError("");
  try{const rows=await api(`/api/companies/${company}/tasks/${id}/comments`);setTaskComments(prev=>({...prev,[id]:rows}));}
  catch(e){setError(e instanceof Error?e.message:"تعذر تحميل مخرجات المهمة");}
 }
 async function runInternalReports(){
  if(!selectedTasks.length){setError("حدد مهمة واحدة على الأقل");return;}
  if(!window.confirm("سيُنشئ النظام تقارير داخلية فقط للمهام التي يبدو أنها تطلب تقريرًا أو ملخصًا. لن تُنفّذ الإجراءات الخارجية ولن تُعلَن المهام مكتملة. متابعة؟"))return;
  setBusy(true);setError("");setMessage("");
  try{
   const result=await api(`/api/companies/${company}/tasks/run-internal-reports`,{method:"POST",body:JSON.stringify({task_ids:selectedTasks})});
   setSelectedTasks([]);await load();
   setMessage(`تم إنشاء ${result.succeeded} تقرير داخلي، وتجاوز ${result.skipped_or_failed} مهمة لا تناسب هذا النوع من التنفيذ. افتح مخرجات كل مهمة لمراجعتها.`);
   if(result.skipped_or_failed>0)setError("بعض المهام لم تُنفّذ لأنها لا تبدو مهام تقارير داخلية.");
   if(executionHistory!==null)await loadExecutionHistory();
  }catch(e){setError(e instanceof Error?e.message:"تعذر إنشاء التقارير الداخلية");}finally{setBusy(false);}
 }
 async function previewInternalActions(){
  if(!selectedTasks.length){setError("حدد مهمة واحدة على الأقل");return;}
  setBusy(true);setError("");setMessage("");
  try{
   const result=await api(`/api/companies/${company}/tasks/preview-internal-actions`,{method:"POST",body:JSON.stringify({task_ids:selectedTasks})});
   const lines=(result.items||[]).map((item:any)=>`#${item.task_id} — ${item.title}\nالإجراء: ${item.action||"لا يوجد"}\nالنتيجة: ${item.valid?"صالح مبدئيًا":"غير صالح"}\n${item.message}`);
   window.alert(`معاينة الإجراءات الداخلية — لم يتم تغيير أي بيانات\n\n${lines.join("\n\n")}`);
   setMessage(`المعاينة فقط: ${result.valid} توجيهًا صالحًا مبدئيًا و${result.invalid} غير صالح. لم تُغيّر أي سجلات.`);
  }catch(e){setError(e instanceof Error?e.message:"تعذرت معاينة الإجراءات الداخلية");}finally{setBusy(false);}
 }
 async function runInternalActions(){
  if(!selectedTasks.length){setError("حدد مهمة واحدة على الأقل");return;}
  const chosen=tasks.filter(t=>selectedTasks.includes(t.id));
  const actionTerms=["ACTION: create_customer","ACTION: create_project","ACTION: create_product","ACTION: update_customer","ACTION: update_project","ACTION: update_product"];
  const actionTasks=chosen.filter(t=>actionTerms.some(term=>`${t.title}\n${t.description||""}`.toUpperCase().includes(term)));
  if(!actionTasks.length){setError("لم يُعثر على توجيه ACTION صريح. راجع صيغة الوصف الموضحة بجانب الزر.");return;}
  if(!window.confirm(`سيتم تنفيذ ${actionTasks.length} إجراء داخلي صريح لإنشاء أو تحديث سجلات عملاء أو مشاريع أو منتجات. راجع أرقام السجلات والحقول قبل المتابعة؛ لا يوجد تراجع تلقائي. متابعة؟`))return;
  setBusy(true);setError("");setMessage("");
  try{
   const result=await api(`/api/companies/${company}/tasks/run-internal-actions`,{method:"POST",body:JSON.stringify({task_ids:actionTasks.map(t=>t.id)})});
   await load();setMessage(`الإجراءات الداخلية: نجح ${result.succeeded} وفشل/تجاوز ${result.failed}. راجع السجلات المنشأة ومخرجات المهام.`);
   if(result.failed>0)setError("لم تُنفّذ بعض المهام؛ راجع توجيه ACTION والحقول المطلوبة.");
   if(executionHistory!==null)await loadExecutionHistory();
  }catch(e){setError(e instanceof Error?e.message:"تعذر تنفيذ الإجراءات الداخلية");}finally{setBusy(false);}
 }
 async function previewSelectedTaskRouting(){
  if(!selectedTasks.length){setError("حدد مهمة واحدة على الأقل");return;}
  setBusy(true);setError("");setMessage("");
  try{
   const result=await api(`/api/companies/${company}/tasks/preview-routing`,{method:"POST",body:JSON.stringify({task_ids:selectedTasks})});
   const lines=(result.items||[]).map((item:any)=>`#${item.task_id} — ${item.title}\nالمسار: ${item.route==="internal_action"?"إجراء داخلي صريح":item.route==="internal_report"?"تقرير داخلي":item.route==="ai_work_product"?"مخرج ذكاء اصطناعي":"محظور حاليًا"}\nالحالة: ${statusAr[item.status]||item.status}\n${item.reason}`);
   window.alert(`معاينة التوجيه — لم يتم تنفيذ أي شيء\n\n${lines.join("\n\n")}`);
   setMessage(`المعاينة فقط: ${result.executable} مهمة قابلة للمعالجة و${result.blocked} محظورة حاليًا. لم تُنشأ مخرجات.`);
  }catch(e){setError(e instanceof Error?e.message:"تعذرت معاينة توجيه المهام");}
  finally{setBusy(false);}
 }
 async function autoRunSelectedTasks(){
  if(!selectedTasks.length){setError("حدد مهمة واحدة على الأقل");return;}
  const chosen=tasks.filter(t=>selectedTasks.includes(t.id));
  const reportTerms=["report","summary","overview","dashboard","تقرير","ملخص","موجز","لوحة","تحليل البيانات"];
  const reports=chosen.filter(t=>reportTerms.some(term=>`${t.title} ${t.description||""}`.toLocaleLowerCase().includes(term)));
  const general=chosen.filter(t=>!reports.some(r=>r.id===t.id));
  if(!window.confirm(`سيتم توجيه ${reports.length} مهمة إلى محرك التقارير الداخلية و${general.length} مهمة إلى توليد مخرجات الذكاء الاصطناعي. هذا لا ينفّذ إجراءات خارجية ولا يُكمل المهام تلقائيًا. متابعة؟`))return;
  setBusy(true);setError("");setMessage("");
  let reportOk=0,reportFailed=0,aiOk=0,aiFailed=0;
  try{
   const batches=(ids:number[])=>Array.from({length:Math.ceil(ids.length/20)},(_,i)=>ids.slice(i*20,(i+1)*20));
   for(const batch of batches(reports.map(t=>t.id))){
    const result=await api(`/api/companies/${company}/tasks/run-internal-reports`,{method:"POST",body:JSON.stringify({task_ids:batch})});
    reportOk+=result.succeeded||0;reportFailed+=result.skipped_or_failed||0;
   }
   for(const batch of batches(general.map(t=>t.id))){
    const result=await api(`/api/companies/${company}/tasks/execute-bulk`,{method:"POST",body:JSON.stringify({task_ids:batch})});
    aiOk+=result.succeeded||0;aiFailed+=result.failed||0;
   }
   setSelectedTasks([]);await load();
   setMessage(`اكتملت المعالجة: ${reportOk} تقرير داخلي، و${aiOk} مخرج ذكاء اصطناعي. لم ينجح أو تم تجاوز ${reportFailed+aiFailed} مهمة. راجع المخرجات قبل اعتماد الإنجاز.`);
   if(reportFailed+aiFailed>0)setError("بعض المهام فشلت أو لم تناسب محرك التنفيذ المختار؛ راجع التفاصيل وسجل التنفيذ.");
   if(executionHistory!==null)await loadExecutionHistory();
  }catch(e){setError(e instanceof Error?e.message:"توقفت المعالجة بسبب خطأ في أحد الطلبات. راجع النتائج وسجل التنفيذ قبل إعادة المحاولة.");}
  finally{setBusy(false);}
 }
 async function executeSelectedTasks(){
  if(!selectedTasks.length){setError("حدد مهمة واحدة على الأقل");return;}
  setBusy(true);setError("");setMessage("");
  try{
   const result=await api(`/api/companies/${company}/tasks/execute-bulk`,{method:"POST",body:JSON.stringify({task_ids:selectedTasks})});
   setSelectedTasks([]);await load();
   setMessage(`تم توليد مخرجات ${result.succeeded} مهمة، وفشل ${result.failed}. راجع المخرجات المحفوظة ضمن تعليقات كل مهمة قبل اعتماد الإنجاز.`);
   if(result.failed>0)setError("تعذر توليد مخرجات لبعض المهام؛ راجع إعدادات الاتصال وسجل الخادم.");
  }catch(e){setError(e instanceof Error?e.message:"تعذر تنفيذ المهام بالذكاء الاصطناعي");}finally{setBusy(false);}
 }
 function downloadTaskOutput(task:Task){
  const comments=taskComments[task.id]||[];
  if(!comments.length){setError("اعرض مخرجات المهمة أولًا قبل تنزيلها");return;}
  const body=[`# ${task.title}`,``, `- رقم المهمة: ${task.id}`, `- الحالة: ${statusAr[task.status]||task.status}`, `- الأولوية: ${priorityAr[task.priority]||task.priority}`, ``, `## الوصف`, task.description||"لا يوجد وصف", ``, `## المخرجات والتعليقات`, ...comments.flatMap((c:any)=>[``, `### ${c.full_name||"مستخدم"} — ${c.created_at?new Date(c.created_at).toLocaleString("ar"):"وقت غير متاح"}`, ``, c.body||""])].join("\n");
  const blob=new Blob(["\uFEFF",body],{type:"text/markdown;charset=utf-8"});
  const url=URL.createObjectURL(blob);const a=document.createElement("a");a.href=url;a.download=`task-${task.id}-output.md`;document.body.appendChild(a);a.click();a.remove();URL.revokeObjectURL(url);
 }
 async function completeAfterReview(id:number){
  if(!window.confirm("هل راجعت المخرج المحفوظ وتأكدت من أن المهمة مكتملة فعلًا؟"))return;
  setBusy(true);setError("");setMessage("");
  try{const result=await api(`/api/companies/${company}/tasks/${id}/complete-after-review`,{method:"POST"});await load();setMessage(result.message||"تم اعتماد اكتمال المهمة بعد المراجعة.");if(executionHistory!==null)await loadExecutionHistory();}
  catch(e){setError(e instanceof Error?e.message:"تعذر اعتماد اكتمال المهمة");}finally{setBusy(false);}
 }
 async function review(id:number,action:"approve"|"reject"){
  setBusy(true);setError("");try{await api(`/api/companies/${company}/tasks/${id}/${action}`,{method:"POST"});await load();setMessage(action==="approve"?"تم اعتماد المهمة":"تم رفض المهمة");}catch(e){setError(e instanceof Error?e.message:"حدث خطأ");}finally{setBusy(false);}
 }
 async function requestPasswordReset(e:React.FormEvent){
  e.preventDefault();setBusy(true);setError("");setMessage("");
  try{const r=await fetch(`${API}/api/auth/password-reset/request`,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({email})});const d=await r.json().catch(()=>({}));if(!r.ok)throw new Error(d.detail||"تعذر إرسال الطلب");setMessage(d.message||"إذا كان البريد مرتبطًا بحساب نشط، فستصل تعليمات الاستعادة إلى البريد.");}
  catch(e){setError(e instanceof Error?e.message:"تعذر طلب استعادة كلمة المرور");}finally{setBusy(false);}
 }
 async function logout(){
  setBusy(true);try{if(token)await api("/api/auth/logout",{method:"POST"});}catch{}finally{try{sessionStorage.removeItem("abos_token");sessionStorage.removeItem("abos_company");sessionStorage.removeItem("abos_role");}catch{}setToken("");setStats(null);setTasks([]);setTaskTotal(0);setTaskOffset(0);setCompanies([]);setTaskComments({});setExecutionHistory(null);setBusy(false);setMessage("تم تسجيل الخروج");}
 }
 return <main dir="rtl"><header><div><h1>AI Business OS</h1><p className="muted">نظام إدارة الشركة والمهام المدعومة بالذكاء الاصطناعي</p></div>{token&&<div className="header-actions"><span className="session-role">{role}</span><button className="button-secondary" onClick={logout} disabled={busy}>تسجيل الخروج</button></div>}</header>
 {token&&<nav className="app-nav" aria-label="التنقل الرئيسي">{[{id:"dashboard",label:"الرئيسية",href:"#dashboard"},{id:"ceo",label:"AI CEO",href:"#ceo"},{id:"task-create",label:"إنشاء مهمة",href:"#task-create"},{id:"tasks",label:"المهام",href:"#tasks"},{id:"agents",label:"الوكلاء",href:"#agents"},{id:"customers",label:"العملاء",href:"/customers",external:true},{id:"projects",label:"المشروعات",href:"/projects",external:true},{id:"products",label:"المنتجات",href:"/products",external:true},{id:"finance",label:"المالية",href:"/finance",external:true},{id:"software-factory",label:"مصنع البرمجيات الذكي",href:"/software-factory",external:true},{id:"business-modules",label:"وحدات الأعمال",href:"#business-modules"}].map(item=><a key={item.id} href={item.href} className={activeSection===item.id?"nav-active":""} onClick={()=>{if(!item.external)setActiveSection(item.id)}}>{item.label}</a>)}</nav>}
 {!token?<section className="auth-shell"><div className="auth-brand"><div className="brand-mark">AI</div><p className="eyebrow">WORKSPACE · BUSINESS OPERATIONS</p><h1>إدارة أعمالك من مكان واحد</h1><p>لوحة موحدة للمهام والعملاء والمشروعات والمالية والوكلاء الذكيين.</p><div className="auth-points"><span>إدارة متعددة الشركات</span><span>مراجعة بشرية قبل الإجراءات</span><span>سجل عمليات قابل للمراجعة</span></div></div><div className="card auth-card"><div className="auth-tabs"><button type="button" className={authMode==="login"?"tab-active":"button-secondary"} onClick={()=>{setAuthMode("login");setError("");setMessage("");}}>تسجيل الدخول</button><button type="button" className={authMode==="reset"?"tab-active":"button-secondary"} onClick={()=>{setAuthMode("reset");setError("");setMessage("");}}>استعادة كلمة المرور</button></div>{authMode==="login"?<><h2>مرحبًا بعودتك</h2><p className="muted">سجّل الدخول للوصول إلى مساحة العمل.</p><form onSubmit={login}><label>البريد الإلكتروني<input autoComplete="username" type="email" required value={email} onChange={e=>setEmail(e.target.value)}/></label><label>كلمة المرور<input autoComplete="current-password" type="password" required value={password} onChange={e=>setPassword(e.target.value)}/></label><button disabled={busy}>{busy?"جارٍ التحقق…":"دخول إلى مساحة العمل"}</button></form><p className="muted small-note">لإنشاء حساب المالك لأول مرة، اتبع تعليمات الإعداد في README.</p></>:<><h2>استعادة كلمة المرور</h2><p className="muted">أدخل بريدك الإلكتروني. إذا كان مرتبطًا بحساب نشط، فستصلك تعليمات الاستعادة.</p><form onSubmit={requestPasswordReset}><label>البريد الإلكتروني<input autoComplete="email" type="email" required value={email} onChange={e=>setEmail(e.target.value)}/></label><button disabled={busy}>{busy?"جارٍ إرسال الطلب…":"إرسال تعليمات الاستعادة"}</button><button type="button" className="button-secondary" onClick={()=>setAuthMode("login")}>العودة إلى تسجيل الدخول</button></form></>}</div></section>
 :<><section id="workspace" className="card"><label>الشركة<select value={company} onChange={e=>switchCompany(e.target.value)}>{companies.map(c=><option key={c.id} value={c.id}>{c.name} — {c.role}</option>)}</select></label></section><section id="dashboard" className="grid">{[["إجمالي المهام",stats?.tasks_total],["بانتظار المراجعة",stats?.tasks_pending],["المهام المعتمدة",stats?.tasks_approved],["الوكلاء",stats?.agents_total],["العملاء",stats?.customers_total],["المشاريع",stats?.projects_total],["المنتجات",stats?.products_total]].map(([label,value])=><div className="card" key={String(label)}><div className="muted">{label}</div><div className="metric">{value??"—"}</div></div>)}</section>
 <section id="ceo" className="card"><div className="row" style={{justifyContent:"space-between",alignItems:"center"}}><div><h2>مركز قيادة AI CEO</h2><p className="muted">موجز إداري مبني على السجلات المحفوظة. التوصيات لا تنفّذ إجراءات ولا تغيّر بيانات الشركة.</p></div><button type="button" disabled={busy} onClick={loadCeoBriefing}> {busy?"جارٍ التحميل…":"تحديث الموجز التنفيذي"}</button></div>
 {ceoBriefing&&<><p className="muted">وقت القراءة: {ceoBriefing.as_of?new Date(ceoBriefing.as_of).toLocaleString("ar"):"غير متاح"} · نوع التحليل: قواعد ومؤشرات محفوظة</p><div className="grid">{[["المهام المفتوحة",ceoBriefing.business_overview?.open_tasks],["المهام المتأخرة",ceoBriefing.business_overview?.overdue_tasks],["العملاء",ceoBriefing.business_overview?.customers_total],["المشاريع",ceoBriefing.business_overview?.projects_total],["المنتجات",ceoBriefing.business_overview?.products_total]].map(([label,value])=><div className="card" key={String(label)}><div className="muted">{label}</div><div className="metric">{value??0}</div></div>)}</div><h3>أولويات مقترحة</h3>{(ceoBriefing.recommendations||[]).map((r:any,index:number)=><div className="task" key={`${r.area}-${index}`}><div className="row"><strong>{r.title}</strong><span className="badge">{r.priority==="high"?"أولوية عالية":r.priority==="medium"?"أولوية متوسطة":"أولوية منخفضة"}</span></div><p>{r.suggested_next_step}</p><p className="muted">المجال: {r.area} · عدد السجلات المرتبطة: {r.evidence_count}</p></div>)}<p className="muted">حالة الأمان: {ceoBriefing.safety?.read_only?"قراءة فقط":"تحقق من إعدادات الأمان"} · الإجراءات المنفذة بواسطة الموجز: {ceoBriefing.safety?.actions_executed??"غير معروف"}</p></>}
 </section>
 {!["viewer"].includes(role)&&<section id="task-create" className="grid"><div className="card"><h2>إضافة مهمة</h2><form onSubmit={e=>submit(e,"task")}><input required minLength={2} placeholder="عنوان المهمة" value={title} onChange={e=>setTitle(e.target.value)}/><textarea placeholder="الوصف" value={description} onChange={e=>setDescription(e.target.value)}/><button disabled={busy}>إضافة مهمة</button></form></div>{["owner","admin","manager"].includes(role)&&<div className="card"><h2>تخطيط ذكي</h2><form onSubmit={e=>submit(e,"plan")}><textarea required minLength={5} placeholder="اكتب هدفًا واضحًا للشركة أو المشروع" value={goal} onChange={e=>setGoal(e.target.value)}/><button disabled={busy}>قسّم الهدف إلى مهام</button></form></div>}</section>}
 <section id="tasks" className="card"><h2>المهام</h2><p className="muted">يمكن بدء المهام المعتمدة دفعة واحدة. بدء المهمة يغيّر حالتها فقط. لإنشاء سجل داخلي استخدم في وصف المهمة توجيهًا صريحًا مثل: ACTION: create_customer ثم NAME: اسم العميل؛ أو create_project / create_product. للتحديث استخدم ACTION: update_customer أو update_project أو update_product مع ENTITY_ID: رقم السجل، ثم الحقول التي تريد تغييرها مثل NAME وDESCRIPTION وEMAIL وSTATUS وPRICE. التحديثات مقيدة بسجلات الشركة الحالية. لا تُنفّذ الأوصاف الحرة كأوامر كتابة تلقائيًا.</p><div className="row"><button type="button" onClick={()=>{const visible=tasks.filter(t=>["approved","in_progress"].includes(t.status));setSelectedTasks(visible.map(t=>t.id));}}>تحديد المهام القابلة للبدء</button><button type="button" disabled={busy||selectedTasks.length===0} onClick={startSelectedTasks}>بدء المحدد ({selectedTasks.length})</button><button type="button" disabled={busy||selectedTasks.length===0||!["owner","admin","manager","operator"].includes(role)} onClick={runInternalReports}>تنفيذ التقارير الداخلية المحددة</button><button type="button" disabled={busy||selectedTasks.length===0} onClick={previewInternalActions}>معاينة الإجراءات الداخلية</button><button type="button" disabled={busy||selectedTasks.length===0||!["owner","admin","manager","operator"].includes(role)} onClick={runInternalActions}>تنفيذ الإجراءات الداخلية الصريحة</button><button type="button" disabled={busy||selectedTasks.length===0} onClick={previewSelectedTaskRouting}>معاينة توجيه المهام</button><button type="button" disabled={busy||selectedTasks.length===0||!["owner","admin","manager","operator"].includes(role)} onClick={autoRunSelectedTasks}>تشغيل المحدد حسب النوع</button><button type="button" disabled={busy||selectedTasks.length===0||!["owner","admin","manager","operator"].includes(role)} onClick={executeSelectedTasks}>توليد مخرجات المهام بالذكاء الاصطناعي</button><button type="button" disabled={busy||selectedTasks.length===0} onClick={exportSelectedTaskOutputs}>تصدير مخرجات المحدد ZIP</button><button type="button" onClick={()=>setSelectedTasks([])}>إلغاء التحديد</button></div><div className="row"><button type="button" onClick={loadExecutionHistory}>عرض سجل التنفيذ</button><button type="button" disabled={busy||selectedTasks.length===0} onClick={showLifecycleSummary}>ملخص دورة حياة المحدد</button>{executionHistory!==null&&<button type="button" onClick={()=>setExecutionHistory(null)}>إخفاء السجل</button>}</div>{executionHistory!==null&&<div className="card"><h3>سجل محاولات التنفيذ وتغييرات الحالة</h3>{executionHistory.length===0?<p className="muted">لا توجد عمليات مسجلة بعد.</p>:executionHistory.map((item:any)=><div className="task" key={item.id}><strong>المهمة #{item.task_id} — {item.action==="task.ai_output_generated"?"تم توليد مخرج":item.action==="task.ai_output_failed"?"فشل توليد المخرج":item.action==="task.internal_report_generated"?"إنشاء تقرير داخلي":item.action==="task.internal_report_skipped"?"تجاوز المهمة لعدم ملاءمتها":"تغيير حالة"}</strong><p className="muted">{item.created_at?new Date(item.created_at).toLocaleString("ar"):"وقت غير متاح"}</p><pre style={{whiteSpace:"pre-wrap",overflowWrap:"anywhere"}}>{JSON.stringify(item.details,null,2)}</pre></div>)}</div>}<div className="row"><label>تصفية الحالة<select value={taskFilter} onChange={e=>setTaskFilter(e.target.value)}><option value="all">كل الحالات</option><option value="pending">بانتظار المراجعة</option><option value="approved">معتمدة</option><option value="rejected">مرفوضة</option><option value="in_progress">قيد التنفيذ</option><option value="completed">مكتملة</option></select></label><label>بحث في المهام<input value={taskSearch} onChange={e=>setTaskSearch(e.target.value)} placeholder="العنوان أو الوصف" onKeyDown={e=>{if(e.key==="Enter"){e.preventDefault();void applyTaskFilters();}}}/></label><button type="button" disabled={busy} onClick={applyTaskFilters}>تطبيق البحث والتصفية</button><button type="button" className="button-secondary" disabled={busy} onClick={()=>{setTaskFilter("all");setTaskSearch("");setSelectedTasks([]);setBusy(true);setError("");load(token,company,0,{status:"all",search:""}).catch(e=>setError(e instanceof Error?e.message:"تعذر مسح التصفية")).finally(()=>setBusy(false));}}>مسح التصفية</button><button type="button" onClick={()=>{const rows=tasks;const safeCell=(value:unknown)=>{let text=String(value??"");if(/^[\s\u0000-\u001f]*[=+\-@]/.test(text))text="'"+text;return `"${text.replace(/"/g,'""')}"`;};const csv=["id,title,description,status,priority",...rows.map(t=>[t.id,t.title,t.description,t.status,t.priority].map(safeCell).join(","))].join("\r\n");const blob=new Blob(["\uFEFF"+csv],{type:"text/csv;charset=utf-8;"});const url=URL.createObjectURL(blob);const a=document.createElement("a");a.href=url;a.download="ai-business-os-tasks.csv";a.click();URL.revokeObjectURL(url);}}>تصدير CSV</button></div><p className="muted">تُطبّق التصفية والبحث على جميع مهام الشركة من الخادم، ثم تُعرض النتائج على صفحات.</p>{tasks.length===0&&<p className="muted">لا توجد مهام مطابقة للبحث أو التصفية.</p>}{tasks.map(t=><div className="task" key={t.id}><div className="row"><label><input type="checkbox" disabled={!["approved","in_progress"].includes(t.status)} checked={selectedTasks.includes(t.id)} onChange={e=>setSelectedTasks(prev=>e.target.checked?[...prev,t.id]:prev.filter(id=>id!==t.id))}/> تحديد</label><div><strong>{t.title}</strong><p className="muted">{t.description}</p>{t.due_at&&<small>الاستحقاق: {new Date(t.due_at).toLocaleString("ar")}</small>}</div><div><span className="badge">{statusAr[t.status]||t.status}</span> <span className="badge">{priorityAr[t.priority]||t.priority}</span></div></div><div className="row"><button type="button" disabled={busy} onClick={()=>loadTaskComments(t.id)}>عرض المخرجات والتعليقات</button><button type="button" disabled={!taskComments[t.id]?.length} onClick={()=>downloadTaskOutput(t)}>تنزيل المخرجات بصيغة Markdown</button></div>{t.status==="in_progress"&&["owner","admin","manager","operator"].includes(role)&&<div className="row"><button type="button" disabled={busy} onClick={()=>completeAfterReview(t.id)}>اعتماد الإنجاز بعد المراجعة</button></div>}{taskComments[t.id]&&<div className="card">{taskComments[t.id].length===0?<p className="muted">لا توجد مخرجات محفوظة لهذه المهمة.</p>:taskComments[t.id].map((c:any)=><div key={c.id} className="task"><strong>{c.full_name} — {new Date(c.created_at).toLocaleString("ar")}</strong><pre style={{whiteSpace:"pre-wrap",overflowWrap:"anywhere"}}>{c.body}</pre></div>)}</div>}{t.status==="pending"&&(t.created_by!==userId||role==="owner")&&["owner","admin","manager"].includes(role)&&<div className="row"><button disabled={busy} onClick={()=>review(t.id,"approve")}>اعتماد</button><button disabled={busy} onClick={()=>review(t.id,"reject")} style={{background:"#b42318"}}>رفض</button></div>}</div>)}<div className="pagination-bar" aria-label="ترقيم صفحات المهام"><span className="muted">عرض {taskTotal===0?0:taskOffset+1}–{Math.min(taskOffset+tasks.length,taskTotal)} من {taskTotal} مهمة</span><div className="row"><button type="button" className="button-secondary" disabled={busy||taskOffset===0} onClick={()=>changeTaskPage(Math.max(0,taskOffset-taskPageSize))}>السابق</button><button type="button" className="button-secondary" disabled={busy||taskOffset+taskPageSize>=taskTotal} onClick={()=>changeTaskPage(taskOffset+taskPageSize)}>التالي</button></div></div></section></>}
 {token&&<div id="agents" className="module-anchor"><AgentConsole company={company} role={role} api={api}/></div>}
 {token&&<div id="business-modules" className="module-anchor"><BusinessModules company={company} role={role} api={api}/></div>}
 {message&&<p className="success" role="status" aria-live="polite">{message}</p>}{error&&<p className="error" role="alert">{error}</p>}{busy&&token&&<div className="loading-indicator" role="status" aria-live="polite"><span className="spinner" aria-hidden="true"/> جارٍ تنفيذ الطلب؛ يرجى الانتظار.</div>}<p className="muted">AI Business OS 2.6.9 · واجهة تطويرية؛ يلزم إكمال اختبارات التكامل والأمن قبل النشر العام.</p></main>;
}
