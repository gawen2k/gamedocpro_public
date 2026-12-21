import { webcrypto } from 'node:crypto';
import { act } from 'react';

/** Waits until the screen stops changing. A fixed delay is too short on a busy machine: responses are checked
 * with SHA-256 on Node's worker threads, so each round also waits for a digest queued behind theirs. */
export async function settle(rounds = 50) {
  for (let same = 0, round = 0; same < 2 && round < rounds; round++) {
    const before = document.body.innerHTML;
    await act(async () => {
      await new Promise(resolve => setTimeout(resolve, 15));
      await webcrypto.subtle.digest('SHA-256', new Uint8Array(1));
    });
    same = before === document.body.innerHTML ? same + 1 : 0;
  }
}

/** Waits for a control that the previous step is still preparing. A missing one fails at its use, as before. */
export async function shown(find: () => unknown) {
  for (let round = 0; round < 50 && !find(); round++) await settle(1);
}
