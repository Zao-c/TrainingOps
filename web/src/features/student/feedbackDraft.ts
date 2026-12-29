/** One pending operation per tenant and opaque student id. No token or free text. */
export type Outcome = 'resolved' | 'still_failing' | 'safety_hazard';
export type Feedback = { class_id: string; session_id: string; operation_id: string; outcome: Outcome; step_index: number };
type Draft = { item: Feedback; expires: number };
export const retention = 48 * 60 * 60 * 1000;
const storeName = 'pending';

function open(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const db = indexedDB.open('trainingops-feedback', 1);
    db.onupgradeneeded = () => db.result.createObjectStore(storeName);
    db.onsuccess = () => resolve(db.result);
    db.onerror = () => reject(db.error);
  });
}

/** Read and reserve in a single transaction across tabs. Resolve only after commit. */
export async function draft(slot: string, proposed?: Feedback, acknowledged?: string) {
  const db = await open();
  try {
    return await new Promise<{ active?: Draft; expired: boolean }>((resolve, reject) => {
      const tx = db.transaction(storeName, 'readwrite');
      const store = tx.objectStore(storeName);
      let active: Draft | undefined;
      let expired = false;
      tx.onabort = () => reject(tx.error);
      tx.oncomplete = () => resolve({ active, expired });
      const cursor = store.openCursor();
      cursor.onsuccess = () => {
        const c = cursor.result;
        if (!c) {
          if (!active && proposed && !expired) {
            active = { item: proposed, expires: Date.now() + retention };
            store.add(active, slot);
          }
          return;
        }
        const row: Draft = c.value;
        if (!Number.isFinite(row?.expires) || row.expires <= Date.now()) {
          if (c.key === slot) expired = true;
          c.delete();
        } else if (c.key === slot) {
          if (acknowledged && row.item?.operation_id === acknowledged) c.delete();
          else active = row;
        }
        c.continue();
      };
    });
  } finally {
    db.close();
  }
}


/** Same-origin tabs queue on the same durable operation. Closing the owner releases
 * the lock. The server still serializes writes for clients without Web Locks. */
export async function withFeedbackLock(slot: string, op: string, task: () => Promise<void>) {
  if (!navigator.locks) return task();
  return navigator.locks.request('trainingops:feedback:' + JSON.stringify([slot, op]),
    {signal: AbortSignal.timeout(25000)}, task);
}
