import {useEffect,useRef,useState} from 'react';
import {api,request,upload} from '../live/api';
import {rulesApi,type Rule} from '../live/rules-api';
import {RuleEditor} from '../rule-editor';
import {accountLabel, dayLabel, Dialog, moneyTotal} from '../ui';
import {commodityAmount} from '../../scripts/formatting.mjs';
import {formatTimestamp} from '../date-time';
import {requestId} from './api';
import {reviewEvidenceLabel,ReviewEvidence,ReviewHistory} from './weekly-history';
import {issueHref,reviewPost,suggestionPath,type ReviewItem,type ReviewLink,type Suggestion} from './weekly-api';

const titles={ 'review-issue':'Weekly review issue','rule-removal':'Remove this rule?',
  'history-diagnostic':'History needs checking','missing-actor':'Who made this change?' };
export const reviewItemTitle = (item:ReviewItem) => item.title||titles[item.kind];

export const reviewItemKey = (item:ReviewItem) => item.target || item.id;
export function reviewEntryDetails(item:ReviewItem) {
  if(!item.entry)return '';
  const totals=Object.entries(item.entry.totals).map(([code,value])=>[code,Number(value)]);
  return [dayLabel(item.entry.date), totals.length&&moneyTotal(Object.fromEntries(totals)),
    item.entry.accounts.map(accountLabel).join(', ')].filter(Boolean).join(' · ');
}

const reviewToken = /\b([a-f0-9]{32}|[a-f0-9]{16})\b/gi;
const sentences = new Intl.Segmenter(undefined,{granularity:'sentence'});

function findingReference(item:ReviewItem,id:string) {
  const link=item.links?.find(link=>link.id===id);
  if(link)return {href:link.href,label:link.label||'Filed statement'};
  const evidence=item.evidence?.find(file=>file.id===id);
  if(evidence)return {href:evidence.href,label:reviewEvidenceLabel(evidence)};
  const source=item.related_sources?.find(record=>record.id===id);
  if(source)return {href:source.href,label:'the related audit line'};
  if(item.source_href?.endsWith('/'+id))return {href:item.source_href,label:'the audit line'};
  return {label:'the referenced record'};
}

function FindingText({text,item}:{text:string;item:ReviewItem}) {
  return text.split(reviewToken).map((part,index)=>{
    if(index%2===0)return part;
    const {href,label}=findingReference(item,part.toLowerCase());
    return href?<a key={index} href={href}>{label}</a>:label;
  });
}

const headingText = (text:string) => text.trim().replace(/\s+/g,' ').replace(/\.$/,'');
function findingHeading(item:ReviewItem,firstPoint:string) {
  if(item.finding_title)return item.finding_title;
  const text=headingText(firstPoint.replace(reviewToken,(_,id)=>findingReference(item,id.toLowerCase()).label));
  const letters=Array.from(text);
  if(letters.length<=60)return text||'Finding';
  const excerpt=letters.slice(0,59).join('');
  const boundary=/\s/u.test(letters[59])?excerpt:excerpt.replace(/\s+\S*$/u,'')||excerpt;
  return boundary.trimEnd()+'…';
}

export function ReviewIssue({id,items,held,revision,onChange,onClose}:{id:string;items:ReviewItem[];held:ReviewItem[];
  revision?:string;onChange:()=>Promise<void>;onClose:()=>void}) {
  // Retain the mounted findings so a background removal cannot interrupt a form in use.
  const seen=useRef(new Map<string,ReviewItem>());
  const [resolved,setResolved]=useState(()=>new Set<string>());
  const visible=new Map([...held,...items].filter(item=>!resolved.has(item.id)).map(item=>[item.id,item]));
  for(const item of visible.values())seen.current.set(item.id,item);
  const ordered=[...seen.current.keys()].filter(key=>visible.has(key));
  const head=visible.values().next().value||seen.current.values().next().value;
  const heading=head&&reviewItemTitle(head);
  return <article className="panel draft-detail weekly-issue" aria-label="Review item">
    <div className="panel-header"><div>
      <h2 tabIndex={-1}>{head?.heading?<a href={head.heading.href}>{heading}</a>:heading||(revision?'Weekly review issue':'Loading review item…')}</h2>
      {head?.entry&&<p className="weekly-entry-details">{reviewEntryDetails(head)}</p>}
    </div></div>
    {[...seen.current].map(([key,previous])=><ReviewFinding key={key} id={key} item={visible.get(key)} previous={previous}
      revision={revision} position={ordered.length>1&&visible.has(key)?`${ordered.indexOf(key)+1} of ${ordered.length}`:undefined}
      showKeepHint={visible.size===1} onResolved={()=>setResolved(ids=>new Set([...ids,key]))}
      onChange={onChange} onClose={onClose}/>)}
    {!visible.size&&revision&&<div className="panel-body weekly-activity">
      <p role="status">This issue is closed or no longer available.</p>
      {!seen.current.size&&<ReviewHistory issue={id} revision={revision}/>}
    </div>}
  </article>;
}

function ReviewFinding({id,item,previous,revision,position,showKeepHint,onResolved,onChange,onClose}:{id:string;item?:ReviewItem;previous:ReviewItem;
  revision?:string;position?:string;showKeepHint:boolean;onResolved:()=>void;onChange:()=>Promise<void>;onClose:()=>void}) {
  const [form,setForm]=useState<'keep'|'answer'|null>(null),[text,setText]=useState(''),[file,setFile]=useState<File>();
  const [error,setError]=useState(''),[busy,setBusy]=useState(false),[stale,setStale]=useState('');
  const [rule,setRule]=useState<{rule:Rule;baseline:Rule;form:Rule;link:ReviewLink}>();
  const last=useRef(previous);
  if(item&&!form&&!rule)last.current=item;
  const current=form||rule?last.current:item||last.current;
  const operation=useRef({signature:'',id:''}),staged=useRef<{id:string;token:string;file:File}|undefined>(undefined),fileInput=useRef<HTMLInputElement>(null);
  const answer=useRef<HTMLTextAreaElement>(null),answerButton=useRef<HTMLButtonElement>(null);
  useEffect(()=>{if(form==='answer')answer.current?.focus();},[form]);

  async function clearUpload(keep?:File) {
    const upload=staged.current;
    if(upload&&upload.file!==keep){
      await api.cancelUpload(upload.id,upload.token);
      staged.current=undefined;
    }
  }
  async function cancelAnswer() {
    setBusy(true);
    try {await clearUpload();setForm(null);setFile(undefined);requestAnimationFrame(()=>answerButton.current?.focus());}
    catch(e){setError((e as Error).message);}finally{setBusy(false);}
  }

  async function act(action:string,actor?:string) {
    setBusy(true);setError('');
    try {
      const path=`review/issues/${encodeURIComponent(id)}/${action}/`;
      let body:Record<string,string>=action==='keep'?{note:text}:action==='answer'?{text}:{};
      if(action==='answer'&&file){
        await clearUpload(file);
        staged.current??={id:(await api.create('',null)).id,token:requestId(),file};
        const {id: draft_id,token}=staged.current;
        await upload(draft_id,file,()=>{},undefined,token);
        body={...body,draft_id};
      } else if(action==='answer') await clearUpload();
      const signature=JSON.stringify([action,body]);
      if(operation.current.signature!==signature)operation.current={signature,id:requestId()};
      if(actor)await reviewPost(`review/unattributed/${encodeURIComponent(id)}`,{actor});
      else await reviewPost(path+(action==='retry'?current!.reply_id:operation.current.id),body);
      operation.current={signature:'',id:''};staged.current=undefined;
      setForm(null);setText('');setFile(undefined);
      if(action==='keep'||actor)onResolved();
      await onChange();
      if(actor)onClose();
      return true;
    } catch(e){setError((e as Error).message);return false;}finally{setBusy(false);}
  }

  async function apply() {
    const suggestion=current?.suggestion;
    if(!suggestion||suggestion.kind==='question-only')return;
    const link={review_issue_id:id,review_suggestion_id:suggestion.id};
    if(suggestion.kind==='entry'){
      window.location.assign(import.meta.env.BASE_URL+'queue/?'+new URLSearchParams({correct:suggestion.target,back:issueHref(id),...link}));return;
    }
    setBusy(true);setError('');
    try {
      const [checked,{rules}]=await Promise.all([request<Suggestion<Rule>>(suggestionPath(link)),rulesApi.list()]);
      const saved=rules.find(rule=>rule.id===checked.target&&rule.version===checked.version);
      if(!saved)throw new Error('Suggestion is out of date');
      setRule({rule:{...saved,...checked.form},baseline:{...saved,...checked.baseline},form:checked.form,link});
    }catch(e){const message=(e as Error).message;setError(message);if(message==='Suggestion is out of date')setStale(suggestion.id);}
    finally{setBusy(false);}
  }

  const finding=current.kind==='review-issue',suggestion=current.suggestion;
  const proposed=suggestion?.kind==='entry'?suggestion.form.entry:suggestion?.kind==='rule'?suggestion.form:null;
  const open=!!item, waiting=current?.followup==='waiting', capped=current?.followup==='capped';
  const decide=current?.decide?.trim();
  const question=decide==='Review the cited record.'?undefined:decide;
  const points=current.points||Array.from(sentences.segment(current.note),part=>part.segment.trim()).filter(Boolean);
  const title=findingHeading(current,points[0]||'');
  const details=!current.finding_title&&headingText(points[0]||'')===title?points.slice(1):points;
  const related=current.related_sources||[];
  const headingId='finding-title-'+id;
  if(!open&&!form&&!rule)return null;
  return <section className="weekly-finding" aria-labelledby={finding?headingId:undefined} id={'finding-'+id}>
    <div className="panel-body weekly-activity">
      {finding&&<>
        <header className="weekly-finding-heading"><h3 id={headingId}>{title}</h3>
          {position&&<span className="live-hint">{position}</span>}
        </header>
        {(current.first_raised||details.length>0)&&<div className="weekly-concern">
          {current.first_raised&&<p className="live-hint">Raised before · {formatTimestamp(current.first_raised)}</p>}
          {details.length>1?<ul>{details.map((point,index)=><li key={index}><FindingText text={point} item={current}/></li>)}</ul>:
            details[0]&&<p><FindingText text={details[0]} item={current}/></p>}
        </div>}
      </>}
      {finding&&question&&<section className="weekly-question"><h4>What to decide</h4><p><FindingText text={question} item={current}/></p>
        {current.choices&&<ul>{current.choices.map((choice,i)=><li key={i}><FindingText text={choice} item={current}/></li>)}</ul>}</section>}
      {waiting&&<p className="live-hint" role="status">Waiting for the reviewer{current?.reason&&` · ${current.reason}`}</p>}
      {capped&&<p className="live-hint" role="status">After ten replies this week, this conversation is going round in circles. Choose Keep as is, edit the entry, or wait for next week to continue.</p>}
      {current?.followup==='failed'&&<div role="status"><p>Reviewer follow-up failed. {current.reason}</p><button className="button" disabled={busy} onClick={()=>void act('retry')}>Retry</button></div>}
      {!finding&&<section><h3>{current.kind==='missing-actor'?'Change awaiting attribution':'Concern'}</h3><p>{current.note}</p></section>}
      {current.source_href&&<section className="weekly-sources"><h4>Evidence</h4><ReviewEvidence files={current.evidence} descriptive/>
        <a href={current.source_href}>Audit line</a>
        {related.map((source,index)=><a key={source.id} href={source.href}>Related audit line{related.length>1&&` ${index+1}`}</a>)}
        {current.links?.filter(link=>link.id!==current.heading?.id).map(link=><a key={link.id} href={link.href}>{link.label||'Filed statement'}</a>)}
      </section>}
      {proposed&&<section className="weekly-suggestion inset" aria-label="Suggested fix">
        <h4>Suggested fix</h4><p>{proposed.description} · {dayLabel(proposed.date)}</p>
        <dl>{proposed.postings.map((posting,index)=><div key={index}>
          <dt>{accountLabel(posting.account)}</dt><dd>{commodityAmount(Number(posting.amount),posting.commodity)}</dd>
        </div>)}</dl>
      </section>}
      {current?.kind==='rule-removal'&&<a className="button" href={current.href}>Open Rules</a>}
      {error&&form!=='keep'&&<p className="live-error" role="alert">{error}</p>}
      {form==='answer'&&<form className="weekly-activity" onSubmit={e=>{e.preventDefault();void act('answer');}}>
        <h3>Answer the reviewer</h3><label>Your answer<textarea ref={answer} className="field" maxLength={2000} value={text} disabled={busy} onChange={e=>setText(e.target.value)}/></label>
        <div className="review-action-row"><input ref={fileInput} type="file" hidden aria-label="Choose a supporting file" onChange={e=>setFile(e.target.files?.[0])}/>
          <button type="button" className="button" disabled={busy} onClick={()=>fileInput.current?.click()}>Attach file</button>
          {file&&<><span>{file.name}</span><button type="button" className="button" disabled={busy} aria-label="Remove attached file" onClick={()=>{setFile(undefined);if(fileInput.current)fileInput.current.value='';}}>Remove</button></>}
        </div><div className="review-action-row"><button type="button" className="button" disabled={busy} onClick={()=>void cancelAnswer()}>Cancel</button>
          <button className="button primary" disabled={busy||!text.trim()&&!file}>{busy?'Sending…':'Send answer'}</button></div>
      </form>}
    </div>
    {open&&finding&&form!=='answer'&&<footer className="weekly-issue-actions">
      <div className="review-action-row">
        {suggestion&&suggestion.kind!=='question-only'&&<button className="button primary" disabled={busy||stale===suggestion.id} onClick={()=>void apply()}>Apply suggestion</button>}
        <button className="button" disabled={busy} onClick={()=>{setError('');setText('');setForm('keep');}}>Keep as is</button>
        <button className="button" ref={answerButton} disabled={busy||waiting||capped} onClick={()=>{setError('');setText('');setForm('answer');}}>Answer</button>
        <button className="button" disabled={busy||waiting||capped} onClick={()=>void act('explain')}>Explain more</button>
      </div>
      {showKeepHint&&<p className="live-hint">Keep as is closes the issue without changing the entry and records your decision and any note.</p>}
    </footer>}
    {finding&&<div className="weekly-conversation"><ReviewHistory issue={id} revision={revision} paused={!!(form||rule)}/></div>}
    {open&&current?.kind==='missing-actor'&&<footer className="detail-footer">
      <button className="button" disabled={busy} onClick={()=>void act('attribute','user')}>You</button>
      <button className="button" disabled={busy} onClick={()=>void act('attribute','agent')}>An agent</button>
    </footer>}
    {form==='keep'&&<Dialog title="Keep as is" labelId="weekly-keep" initialFocus="#weekly-keep-note" onClose={()=>{if(!busy)setForm(null);}}>
      <form onSubmit={e=>{e.preventDefault();void act('keep');}}>
        <div className="settings-body"><p>{title}{question&&<> · <FindingText text={question} item={current}/></>}</p>
          <label>Resolution note (optional)<textarea id="weekly-keep-note" className="field" maxLength={2000} value={text} disabled={busy} onChange={e=>setText(e.target.value)}/></label>
          <p className="live-hint">Your note appears in Review › Change history.</p>{error&&<p className="live-error" role="alert">{error}</p>}</div>
        <footer className="dialog-footer"><button type="button" className="button" disabled={busy} onClick={()=>setForm(null)}>Cancel</button>
          <button className="button primary" disabled={busy}>Keep as is</button></footer>
      </form>
    </Dialog>}
    {rule&&<RuleEditor rule={rule.rule} review={{...rule,explain:()=>act('explain')}} onClose={()=>setRule(undefined)} onSaved={async()=>{onResolved();await onChange();}}/>}
  </section>;
}
