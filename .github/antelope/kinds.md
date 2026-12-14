# Kind guide

One line per antelope finding kind: the alleged bug and the minimum evidence to inspect. From `prompts/result-verify.md` on the `prompts` branch.

- `self-deadlock`: one execution reacquires the same non-reentrant lock while still holding it; trace lock identity, modes, guard lifetime, and every edge to the reacquisition.
- `order-inversion`: parallel executions acquire the same lock identities in a cyclic order; prove each held-to-acquired edge, alias identity, overlap, and absence of common serialization.
- `recursive-read-lock`: one execution takes a read lock again while still holding a read guard on the same instance. LiteBox's own RwLock (`litebox::sync::RwLock`) blocks new readers while a writer waits, so this deadlocks if another thread calls `write()` between the two reads. `std::sync::RwLock` gives no guarantee either; only `spin::RwLock` lets readers in past a waiting writer. Never dismiss a finding because "RwLock allows recursive reads". Check that the first guard is still held at the second read, that both are the same instance, and that another thread can call `write()` on it. If the lock's type is not shown, assume LiteBox's.
- `lock-held-across-wait`: a lock remains held during a blocking wait and can prevent the wake/progress path; inspect exact drop scope, wait blocking behavior, and the other path's lock need. A held read guard counts too: once a writer waits on a LiteBox RwLock, a wake path that only reads it is blocked as well.
- `lock-held-across-join`: a lock remains held while joining a thread that may need it; inspect spawn captures, child reachability, lock identity, guard lifetime, and join order.
- `wait-without-loop`: a condition-variable wait is not protected by predicate rechecking in a loop; inspect the predicate, CFG loop, spurious wakeups, and check-to-wait race.
- `condvar-mutex-mismatch`: one condition variable is used with different mutex identities; trace every wait pairing and prove whether identities can reach the same instance.
- `missing-notify`: a reachable wait has no reachable matching notifier; inspect all wake paths, foreign callbacks, shutdown paths, timeouts, and closed-world completeness.
- `store-before-notify`: predicate publication before notification lacks ordering needed by the waiter; inspect exact store/load orderings, mutex protection, fences, and synchronizes-with edges.
- `signal-stealing`: `notify_one` may wake a waiter for a different predicate and strand the intended waiter; inspect concurrent waiter predicates, channel identity, rechecks, and later notifications.
- `wait-channel-mismatch`: a futex-like wait blocks on a channel different from the predicate it observes; trace address/identity derivation for the loaded predicate, wait, and wake.
- `inconsistent-store`: stores to one atomic mix publication-strength semantics incompatibly; inspect every store/RMW ordering, role, reachability, and whether releases are actually required.
- `inconsistent-load`: loads from one atomic mix acquisition-strength semantics incompatibly; inspect every load/RMW ordering, gating use, reachability, and whether acquires are actually required.
- `dangling-acquire`: an acquire operation has no feasible release publication to synchronize with; inspect all writes/RMWs, initialization, foreign publication, reachability, and atomic identity.
- `dangling-release`: a release publication has no feasible acquire consumer; inspect all reads/RMWs, thread reachability, foreign consumers, and atomic identity.
- `rmw-under-ordered`: an RMW participating in a release sequence is too weak for its protocol role; inspect modification order, preceding release, following acquire, RMW semantics, and required payload visibility.
- `mixed-strong-store`: one location mixes strong stores in a way that breaks a single publication protocol; inspect writer roles, ordering, epochs, and whether operations belong to distinct protocols or instances.
- `cas-failure-stronger-than-success`: compare-exchange failure ordering is stronger than its success ordering or otherwise invalid; inspect both literal orderings and the Rust compare-exchange constraints.
- `acquire-with-relaxed-store`: a consumer acquire expects publication from a producer's relaxed store; inspect payload-before-flag order, store ordering/fences, observed value, and actual synchronizes-with edge.
- `release-with-relaxed-load`: a producer release is consumed by a relaxed gating load; inspect flag/payload protocol, load ordering/fences, control dependence, and actual synchronizes-with edge.
- `unordered-handshake`: producer and consumer communicate through an atomic without a complete release/acquire path; inspect both sides, fences, RMW release sequences, gating, and payload access.
- `lost-wakeup-spin`: a check-then-sleep/spin handshake can miss the state transition or wake; inspect interleavings between predicate check, waiter registration/blocking, store, and wake.
- `needs-seqcst`: relaxed/acquire-release atomics permit a cross-thread store-buffer cycle forbidden only by sequential consistency; prove the cycle, operation order, observed outcome, MHP, and lack of locks/fences that break it.
- `compound-atomicity`: parallel handlers split one logical check/update across separately protected regions; inspect shared identity, dependency, interleaving, revalidation, and whether a common critical section makes it atomic.
- `missing-arrival`: a barrier can wait for more participants than can reach the matching arrival; inspect participant count, all thread paths, early exits, repeated phases, and barrier identity.
- `lock-held-across-barrier`: a lock held at barrier arrival can block another required participant; inspect guard lifetime, participant paths, lock identity, and whether all arrivals can occur.
- `hold-and-wait`: a thread holds one lock while blocking on another resource (lock, channel, join, wait) that a second thread holding the first resource needs; prove both edges, identities, and overlap.
