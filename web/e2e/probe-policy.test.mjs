import { test } from 'node:test';
import assert from 'node:assert/strict';
import { watchReadiness, probeDelay } from '../src/features/student/recovery.ts';

test('bounded exponential jitter', () => {
  for (const [i, upper] of [500,1000,2000,4000,4000,4000,4000].entries()) {
    assert.equal(probeDelay(i, () => 0), upper / 2);
    assert.equal(probeDelay(i, () => .99999), upper);
  }
});

for (const mode of ['offline','cancel','exhaust','recover','denied']) {
  test(mode, async t => {
    const callbacks = [];
    const events = [];
    let requests = 0;
    Object.defineProperty(navigator, 'onLine', {value:mode !== 'offline', configurable:true});
    t.after(() => delete navigator.onLine);
    t.mock.method(globalThis,'setTimeout',fn => {callbacks.push(fn);return 0;});
    t.mock.method(globalThis,'fetch',async (path,options) => {
      assert.equal(path,'/api/ready');
      assert.equal(options.cache,'no-store');
      requests++;
      if (mode === 'exhaust') throw new TypeError('offline');
      return {ok:mode !== 'denied',json:async()=>({ready:requests === 2})};
    });
    const stop=watchReadiness({operation:'abc',attempt:0},
      next=>events.push(next),()=>events.push('stop'));
    if(mode==='cancel') stop();
    while(callbacks.length) {
      await callbacks.shift()();
      assert.ok(requests<=7);
    }
    if(mode==='recover') assert.deepEqual(events,[{operation:'abc',attempt:2}]);
    else if(mode==='cancel'||mode==='offline') {
      assert.equal(requests,0);
      assert.deepEqual(events,[]);
    } else {
      assert.equal(requests,7);
      assert.deepEqual(events,['stop']);
    }
  });
}
