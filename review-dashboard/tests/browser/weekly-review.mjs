import assert from 'node:assert/strict';
import {forward,hold,settleTasks,withoutValidator} from './held.mjs';
import {fixtureContext} from './suites.mjs';

const runId = 'a'.repeat(32);
const profile = {adapter:{id:'fixture-review',display_name:'Fixture reviewer'},model:'fixture-review-model',effort:'high'};
const gate = {state:'ready',reason:null};
const clock = new Date('2026-11-22T10:00:00Z');

export async function runWeeklyReview({page:shared,base,persona,theme,expect,record,snap}) {
  // page.clock belongs to the whole browser context, so the controlled clock gets its own context.
  const context = await fixtureContext(shared.context().browser(),persona,theme,shared.viewportSize());
  const page = await context.newPage(), errors = [];
  page.on('pageerror',error=>errors.push(error.message));
  await page.route('**/*',route=>route.request().url().startsWith(base)?route.continue():route.abort('blockedbyclient'));
  const go = async path=>{
    await page.goto(base+path);
    await expect(page.locator('.content h1').first()).toBeVisible();
    await page.waitForLoadState('networkidle');
  };
  const status = {enabled:false,day:'Monday',active:null,history:[],next_offset:null,gate,agent_pause:null};
  const weekly = '**/api/review/weekly*', schedule = '**/api/settings/weekly-review', agent = '**/api/agent-status';
  const saves = [], actions = [];
  let inherited = false;
  await page.route(agent, async route => {
    const response = await route.fetch();
    await route.fulfill({response,json:{...await response.json(),reviewer:{...gate,...profile,inherited}}});
  });
  await page.route(weekly, route => {
    if (route.request().method() === 'POST') {
      actions.push(route.request().postDataJSON());
      status.active = {run_id:runId,state:'waiting',reason:'Waiting for foreground work',checked:3,issues:0,
        batch_count:4,committed_batches:1,adapter:'fixture-review',model:profile.model,effort:profile.effort};
      return route.fulfill({json:{run_id:runId}});
    }
    return route.fulfill({json:status});
  });
  await page.route(schedule, route => {
    const body = route.request().postDataJSON();
    saves.push(body);
    Object.assign(status,{enabled:body.enabled,day:body.day});
    return route.fulfill({json:{enabled:body.enabled,day:body.day}});
  });
  try {
    await page.clock.install({time:clock});
    await go('review');
    await page.locator('.identity:visible').click();
    const settings = page.getByRole('dialog',{name:'Settings'});
    await expect(settings.getByText('Fixture reviewer · fixture-review-model · high',{exact:true})).toBeVisible();
    await settings.getByLabel('Run a review every week').check();
    await settings.getByLabel('Day',{exact:true}).selectOption('Thursday');
    await settings.getByRole('button',{name:'Save changes'}).click();
    await expect(settings).toHaveCount(0);
    assert.deepEqual(saves.map(({enabled,day})=>({enabled,day})),[{enabled:true,day:'Thursday'}]);
    assert.match(saves[0].request_id,/^[a-f0-9]{32}$/);
    inherited = true;
    await go('review');
    await page.locator('.identity:visible').click();
    await expect(settings.getByText('Same as adding')).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(settings).toHaveCount(0);
    await page.getByRole('button',{name:'Weekly review',exact:true}).click();
    await page.clock.pauseAt(new Date(await page.evaluate(()=>Date.now())+1000));
    await page.getByRole('button',{name:'Review now'}).click();
    await expect(page.getByText('Waiting for foreground work',{exact:true})).toBeVisible();
    assert.equal(actions[0].action,'start');
    await snap('weekly-review-waiting',{target:page});
    status.agent_pause = {kind:'usage_limit',reason:'Fixture limit',resumes_at:'2026-11-22T10:30:00Z'};
    await settleTasks(page);
    await page.clock.runFor(2000);
    await expect(page.getByRole('heading',{name:'Paused for usage limit'})).toBeVisible();
    await snap('weekly-review-usage',{target:page});
    status.agent_pause = {kind:'auth',reason:'Fixture sign-in',resumes_at:'2026-11-22T10:30:00Z'};
    await settleTasks(page);
    await page.clock.runFor(2000);
    await expect(page.getByText('make agent-login ROLE=review')).toBeVisible();
    await expect(page.getByText(/Sign in to Fixture reviewer/)).toBeVisible();
    status.agent_pause = null;
    Object.assign(status.active,{state:'failed',stage:'summary',retry_action:'retry-summary',reason:'Fictional report retry'});
    await settleTasks(page);
    await page.clock.runFor(2000);
    await page.getByRole('button',{name:'Retry summary'}).click();
    assert.equal(actions.at(-1).action,'retry-summary');
    assert.equal(actions.at(-1).run_id,runId);
    record('weekly-review-settings-and-wait-states');
    status.active = null;
    status.agent_pause = null;
    const issue = 'b'.repeat(32), source = 'c'.repeat(32);
    const issueHref = base+'queue/?review_issue_id='+issue;
    status.history = [{
      run_id:runId, status:'completed', ended:clock.toISOString(), period:['2026-11-09','2026-11-15'],
      adapter:'fixture-review', model:profile.model, effort:profile.effort, checked:36, issues:1, carried:1, rule_proposals:0,
      report:{fine:[{number:1,reason:'The balances agree.',lines:[source]}],
        decisions:[{number:2,id:'d'.repeat(32),issue_id:issue,href:new URL(issueHref).pathname+new URL(issueHref).search,
          source_href:base+'api/review/sources/'+source,status:'open',title:'Blue Kite Books',
          first_raised:'2026-11-09T10:00:00Z',decide:'Was the invoice in EUR or USD?',evidence:[]}],
        patterns:[{number:3,note:'<strong>Two receipt dates moved.</strong>',suggested_change:'Show the receipt time zone.'}]}
    }];
    await settleTasks(page);
    await page.clock.runFor(2000);
    await page.getByRole('button',{name:'View report',exact:true}).first().click();
    const decisions = page.getByRole('region',{name:'Decisions',exact:true});
    await expect(decisions.getByRole('link',{name:'Blue Kite Books',exact:true})).toHaveAttribute('href',new URL(issueHref).pathname+new URL(issueHref).search);
    await expect(decisions.locator('li')).toHaveAttribute('value','2');
    await expect(decisions.getByText(/Raised before/)).toBeVisible();
    await expect(page.getByText('<strong>Two receipt dates moved.</strong>')).toBeVisible();
    const bounds = await decisions.boundingBox(), fine = await page.getByRole('region',{name:'What was fine'}).boundingBox();
    if (page.viewportSize().width > 760) assert.ok(fine.x >= bounds.x+bounds.width);
    else assert.ok(fine.y >= bounds.y+bounds.height);
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'Report fits the viewport');
    assert.deepEqual(errors,[]);
    await snap('weekly-review-report',{target:page});
    record('weekly-review-report-links-carry-over');
  } finally {
    await context.close();
  }
}

export async function runWeeklyReviewIssue({page,base,expect,go,control,refresh,record,snap,quiesce}) {
  await quiesce();
  await control('reset-review',{});
  const grouped = await control('weekly-review-issue',{duplicate:true});
  await go('queue/');
  const queueLinks = page.locator('a[href*="?review_issue_id="]');
  await expect(page.getByRole('region',{name:'Needs you'}).getByRole('link',{name:new RegExp(grouped.saved)}).and(queueLinks)).toHaveCount(1);
  await go('queue/?review_issue_id='+grouped.duplicate);
  const card = page.getByRole('article',{name:'Review item'});
  const firstTitle='Confirm the shop on the receipt', secondTitle='The receipt linked to Meadow receipt shows the next…';
  const first=card.getByRole('region',{name:firstTitle,exact:true}), finding=card.getByRole('region',{name:secondTitle,exact:true});
  await expect(first.getByRole('heading',{name:firstTitle,exact:true})).toBeVisible();
  await expect(finding.getByRole('heading',{name:secondTitle,exact:true})).toBeVisible();
  await expect(first.getByText('1 of 2',{exact:true})).toBeVisible();
  await expect(finding.getByText('2 of 2',{exact:true})).toBeVisible();
  await expect(card.getByRole('heading',{name:grouped.saved}).getByRole('link')).toHaveAttribute('href',new RegExp('entry='+grouped.entry_id));
  await expect(finding.getByRole('listitem')).toHaveCount(3);
  await expect(finding).not.toContainText(/[a-f0-9]{16}/i);
  await expect(finding.getByRole('link',{name:grouped.saved})).toHaveCount(2);
  for(const point of [first,finding]){
    await expect(point.getByRole('link',{name:'Audit line',exact:true})).toHaveAttribute('href',/\/api\/review\/sources\/[a-f0-9]{32}$/);
  }
  const amount=(await card.locator('.weekly-entry-details').innerText()).split(' · ')[1];
  const suggestion=first.getByRole('region',{name:'Suggested fix',exact:true});
  const postings=suggestion.locator('dl > div');
  await expect(postings).toHaveCount(2);
  await expect(postings.nth(0).locator('dt')).toHaveText('Review Coverage');
  await expect(postings.nth(0).locator('dd')).toHaveText(amount);
  await expect(postings.nth(1).locator('dt')).toHaveText('Willow Review');
  await expect(postings.nth(1).locator('dd')).toHaveText('−'+amount);
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'Grouped card fits the viewport');
  await snap('weekly-review-grouped-card');
  const queue = '**/api/drafts?include_added=true&include_review=true';
  await finding.getByRole('button',{name:'Answer',exact:true}).click();
  const heldAnswer = finding.getByLabel('Your answer'), heldSend = finding.getByRole('button',{name:'Send answer'});
  const heldGroup = await hold(page,queue,{limit:10000,transform:body=>{
    const data=JSON.parse(body);
    data.review.items=data.review.items.filter(row=>row.id!==grouped.id);
    data.review.needs_you+=100; // The live subtitle confirms this snapshot reached the app.
    return JSON.stringify(data);
  }});
  try {
    await refresh();
    await heldGroup.ready;
    await heldAnswer.fill('It was paid the next morning.');
    await heldSend.hover();
    const before=await heldSend.boundingBox();
    await heldGroup.release();
    await expect(page.getByText(/^10\d need your attention$/)).toBeVisible();
    await expect(heldAnswer).toHaveValue('It was paid the next morning.');
    await expect(heldAnswer).toBeFocused();
    await expect(heldSend).toBeEnabled();
    const after=await heldSend.boundingBox();
    for(const axis of ['x','y']) assert.ok(Math.abs(after[axis]-before[axis])<=2,axis);
  } finally {await heldGroup.release();}
  await finding.getByRole('button',{name:'Cancel',exact:true}).click();
  await refresh();
  await page.waitForLoadState('networkidle');
  await finding.getByRole('button',{name:'Keep as is',exact:true}).click();
  const afterKeep=await hold(page,queue,{limit:10000,transform:body=>body,
    accept:body=>!JSON.parse(body).review.items.some(row=>row.id===grouped.duplicate)});
  try {
    const kept = page.waitForRequest(request=>request.url().includes('/keep/')&&request.method()==='POST');
    void kept.catch(()=>{});
    await page.getByRole('dialog',{name:'Keep as is'}).getByRole('button',{name:'Keep as is',exact:true}).click();
    assert.ok((await kept).url().includes('/issues/'+grouped.duplicate+'/keep/'));
    await afterKeep.ready;
    await expect(finding).toHaveCount(0);
    await expect(first).toBeVisible();
    await expect(first.getByText('1 of 2',{exact:true})).toHaveCount(0);
  } finally {await afterKeep.release();}
  record('weekly-review-groups-stored-findings-and-keeps-decisions-separate');
  await quiesce();
  await control('reset-review',{});
  const seed = await control('weekly-review-issue',{carried:true});
  const url = 'queue/?review_issue_id='+seed.id;
  const dialog = page.getByRole('dialog',{name:'Keep as is'});
  const issue = page.getByRole('article',{name:'Review item'});
  const cappedQueue = forward(page,async(response,route)=>{
    const payload=await response.json();
    const item=payload.review.items.find(row=>row.id===seed.id);
    if(item){
      item.followup='capped';
      item.finding_title='Shop name needs confirmation';
      item.points=['The shop name on the receipt is unclear.'];
      item.evidence=[
        {path:'Bills/workshop-receipt.jpg',href:base+'bills/workshop-receipt.jpg'},
        {path:'Bills/CardStatement-2026-10-31.pdf',href:base+'bills/CardStatement-2026-10-31.pdf#page=2'},
      ];
    }
    await route.fulfill({response,headers:withoutValidator(response.headers()),json:payload});
  },{fetch:request=>({headers:withoutValidator(request.headers())})});
  const legacyQueue = forward(page,async(response,route)=>{
    const payload=await response.json();
    const item=payload.review.items.find(row=>row.id===seed.id);
    if(item)item.decide='Review the cited record.';
    await route.fulfill({response,headers:withoutValidator(response.headers()),json:payload});
  },{fetch:request=>({headers:withoutValidator(request.headers())})});
  const replyId='8'.repeat(32), replyError="The reviewer's reply couldn't be used";
  const failedQueue = forward(page,async(response,route)=>{
    const payload=await response.json();
    const item=payload.review.items.find(row=>row.id===seed.id);
    if(item)Object.assign(item,{followup:'failed',reply_id:replyId,reason:replyError});
    await route.fulfill({response,headers:withoutValidator(response.headers()),json:payload});
  },{fetch:request=>({headers:withoutValidator(request.headers())})});
  const retryPath=`**/api/review/issues/${seed.id}/retry/${replyId}`;
  const retryReply=route=>route.fulfill({json:{reply_id:replyId}});
  try {
    await page.route(queue,failedQueue);
    await page.route(retryPath,retryReply);
    try {
      await go(url);
      await expect(issue.getByRole('status').filter({hasText:replyError})).toBeVisible();
      const retried=page.waitForRequest(request=>request.url().endsWith(`/issues/${seed.id}/retry/${replyId}`));
      await issue.getByRole('button',{name:'Retry',exact:true}).click();
      assert.deepEqual((await retried).postDataJSON(),{});
      record('weekly-review-failed-reply-offers-retry');
    } finally {
      await page.unroute(retryPath,retryReply);
      await page.unroute(queue,failedQueue);
    }
    await page.route(queue,cappedQueue);
    try{
      await go(url);
      await expect(issue.getByRole('heading',{name:'Shop name needs confirmation',exact:true})).toBeVisible();
      await expect(issue.getByRole('link',{name:'Receipt photo',exact:true})).toHaveAttribute('href',base+'bills/workshop-receipt.jpg');
      await expect(issue.getByRole('link',{name:'Card statement, page 2',exact:true})).toHaveAttribute('href',base+'bills/CardStatement-2026-10-31.pdf#page=2');
      await expect(issue.getByText(/going round in circles/)).toContainText('Choose Keep as is, edit the entry, or wait for next week');
      await expect(issue.getByRole('button',{name:'Answer',exact:true})).toBeDisabled();
      await expect(issue.getByRole('button',{name:'Explain more',exact:true})).toBeDisabled();
      await expect(issue.getByRole('button',{name:'Keep as is',exact:true})).toBeEnabled();
      await snap('weekly-review-reply-cap');
      record('weekly reply cap explains the choices and leaves Keep as is available');
    }finally{await page.unroute(queue,cappedQueue);}
    await page.route(queue,legacyQueue);
    try{
      await go(url);
      await expect(issue.getByRole('heading',{name:firstTitle,exact:true})).toBeVisible();
      await expect(issue.getByRole('heading',{name:'What to decide'})).toHaveCount(0);
    }finally{await page.unroute(queue,legacyQueue);}
    await go(url);
    await expect(issue.getByRole('heading',{name:'What to decide'}).locator('..')).toContainText('Which shop was this?');
    await expect(issue.getByText(/Raised before/)).toBeVisible();
    await expect(issue.getByText(/closes the issue without changing the entry and records your decision and any note/)).toBeVisible();
    const card=await issue.boundingBox(), buttons=[];
    for(const name of ['Apply suggestion','Keep as is','Answer','Explain more']){
      const rect=await issue.getByRole('button',{name,exact:true}).boundingBox();
      assert.ok(rect.x>card.x+8 && rect.x+rect.width<card.x+card.width-8,`${name} fits within the card padding`);
      buttons.push(rect);
    }
    if(page.viewportSize().width>=1001)for(const rect of buttons)assert.ok(Math.abs(rect.y-buttons[0].y)<1,'The review actions share a row');
    await snap('weekly-review-issue-actions');
    record('Carried issue actions fit inside the card and legacy issues omit the generic question');
    await issue.getByRole('button',{name:'Apply suggestion'}).click();
    const editor = page.getByRole('article',{name:'Edit entry'});
    await expect(editor.getByLabel('Description',{exact:true})).toHaveValue('Paper Kite Workshop');
    await expect(editor.getByText(/Saved.*Meadow receipt/)).toBeVisible();
    await editor.getByRole('button',{name:'Back to review item'}).click();
    await expect(issue.getByRole('button',{name:'Apply suggestion'})).toBeVisible();

    await issue.getByRole('button',{name:'Keep as is'}).click();
    await expect(dialog.getByLabel('Resolution note (optional)')).toBeFocused();
    await page.keyboard.press('Escape');
    await expect(dialog).toHaveCount(0);
    await expect(issue.getByRole('button',{name:'Keep as is'})).toBeFocused();
    await issue.getByRole('button',{name:'Answer',exact:true}).click();
    const answer = issue.getByLabel('Your answer'), send = issue.getByRole('button',{name:'Send answer'});
    const held = await hold(page,queue,{transform:body => {
      const next=JSON.parse(body);next.review.items=[];next.review.needs_you=0;return JSON.stringify(next);
    }});
    try {
      await refresh();await held.ready;
      await answer.fill('A newer answer');await send.hover();const before=await send.boundingBox();
      await refresh();await held.release();
      await expect(answer).toHaveValue('A newer answer');
      await expect(send).toBeEnabled();
      const after=await send.boundingBox();for(const key of ['x','y','width','height'])assert.ok(Math.abs(after[key]-before[key])<1,key);
    } finally {await held.release();}
    record('weekly-review-poll-preserves-open-form');

    await answer.fill('');
    await issue.getByLabel('Choose a supporting file').setInputFiles({name:'Paper Kite invoice.pdf',mimeType:'application/pdf',buffer:Buffer.from(await (await fetch(base+'__test/blank-pdf',{method:'POST'})).arrayBuffer())});
    await expect(send).toBeEnabled();
    const submitted = page.waitForRequest(request=>request.url().includes('/answer/')&&request.method()==='POST');
    await send.click();
    const body = (await submitted).postDataJSON();
    assert.equal(body.text,'');assert.match(body.draft_id,/^[a-f0-9]{32}$/);
    await expect(issue.getByText('Conversation',{exact:true})).toBeVisible();
    await snap('weekly-review-attachment');
    await go('explorer/?month=2026-10&entry='+seed.entry_id);
    await expect(page.getByRole('heading',{name:'Entry history'})).toBeVisible();
    await expect(page.getByText('Owner answer',{exact:true})).toBeVisible();

    await go(url);
    await issue.getByRole('button',{name:'Apply suggestion'}).click();
    await expect(editor.getByLabel('Description',{exact:true})).toHaveValue('Paper Kite Workshop');
    await editor.getByRole('button',{name:'Check entry'}).click();
    const saved = page.waitForRequest(request=>request.url().includes('/corrections/')&&request.method()==='POST');
    await editor.getByRole('button',{name:'Save',exact:true}).click();
    assert.equal((await saved).postDataJSON().review_suggestion_id,seed.suggestion_id);
    await expect(page.getByRole('heading',{name:'Correction saved',exact:true})).toBeVisible({timeout:120000});
    await go('review');
    await page.getByText('Change history',{exact:true}).click();
    await expect(page.getByText('Correction saved',{exact:true})).toBeVisible();
    record('weekly-review-issue-editor-and-attachment');
  } finally {
    await quiesce();await control('reset-review',{});
  }
}
