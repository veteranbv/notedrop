---- MODULE WaitClaim ----
\* @covers: notedrop/store.py
\* @covers: notedrop/fs.py
\* The local lock behind "one wait per alias": two waits and two joins that name the same
\* alias on one machine. The lock is flock() on `.claims/<alias>/`.
\*
\* 1. Store.wait() (notedrop/store.py:1412-1420) claims the lock with fs.try_claim()
\*    (notedrop/fs.py:208-227) and holds it exclusively until it ends. A second wait is refused.
\* 2. Store.join_warnings() (notedrop/store.py:1169-1196) shares the lock for a moment to see
\*    whether a wait runs, and warns if it cannot.
\*
\* A probe blocks an exclusive attempt too. A wait that started during a join was refused with
\* "already has an active local wait" although there was none. So a wait that fails to get the
\* exclusive lock tries a shared one: only another wait makes that fail as well. If it succeeds,
\* the wait drops it and retries unless its deadline has expired.
\*
\* Not modeled: other machines and other state directories, which cannot see the lock.

EXTENDS Naturals, FiniteSets

Waits == {"w1", "w2"}
Joins == {"j1", "j2"}
Procs == Waits \cup Joins

VARIABLES
    pc,
    exclusive,      \* processes that hold LOCK_EX
    shared,         \* processes that hold LOCK_SH
    falseRefusal,   \* a wait was refused while no wait held the lock
    falseWarning    \* a join warned while no wait held the lock

vars == <<pc, exclusive, shared, falseRefusal, falseWarning>>

TypeOK ==
    /\ pc \in [Procs -> {"start", "blocked", "checked", "waiting", "looking",
                         "refused", "timed_out", "ended"}]
    /\ exclusive \subseteq Procs
    /\ shared \subseteq Procs
    /\ falseRefusal \in BOOLEAN
    /\ falseWarning \in BOOLEAN

Init ==
    /\ pc = [p \in Procs |-> "start"]
    /\ exclusive = {}
    /\ shared = {}
    /\ falseRefusal = FALSE
    /\ falseWarning = FALSE

Goto(p, label) == pc' = [pc EXCEPT ![p] = label]

\* flock(LOCK_EX | LOCK_NB) succeeds only if no other process holds the lock in any way.
CanExclude(p) == (exclusive \cup shared) \subseteq {p}
\* flock(LOCK_SH | LOCK_NB) succeeds unless another process holds it exclusively.
CanShare(p) == exclusive \subseteq {p}

WaitClaims(w) ==
    /\ pc[w] = "start"
    /\ CanExclude(w)
    /\ exclusive' = exclusive \cup {w}
    /\ Goto(w, "waiting")
    /\ UNCHANGED <<shared, falseRefusal, falseWarning>>

WaitIsBlocked(w) ==
    /\ pc[w] = "start"
    /\ ~CanExclude(w)
    /\ Goto(w, "blocked")
    /\ UNCHANGED <<exclusive, shared, falseRefusal, falseWarning>>

WaitFindsOnlyProbes(w) ==
    /\ pc[w] = "blocked"
    /\ CanShare(w)
    /\ shared' = shared \cup {w}
    /\ Goto(w, "checked")
    /\ UNCHANGED <<exclusive, falseRefusal, falseWarning>>

WaitIsRefused(w) ==
    /\ pc[w] = "blocked"
    /\ ~CanShare(w)
    /\ falseRefusal' = (falseRefusal \/ exclusive \cap Waits = {})
    /\ Goto(w, "refused")
    /\ UNCHANGED <<exclusive, shared, falseWarning>>

WaitTimesOut(w) ==
    /\ pc[w] = "checked"
    /\ shared' = shared \ {w}
    /\ Goto(w, "timed_out")
    /\ UNCHANGED <<exclusive, falseRefusal, falseWarning>>

WaitRetries(w) ==
    /\ pc[w] = "checked"
    /\ shared' = shared \ {w}
    /\ Goto(w, "start")
    /\ UNCHANGED <<exclusive, falseRefusal, falseWarning>>

JoinLooks(j) ==
    /\ pc[j] = "start"
    /\ CanShare(j)
    /\ shared' = shared \cup {j}
    /\ Goto(j, "looking")
    /\ UNCHANGED <<exclusive, falseRefusal, falseWarning>>

JoinWarns(j) ==
    /\ pc[j] = "start"
    /\ ~CanShare(j)
    /\ falseWarning' = (falseWarning \/ exclusive \cap Waits = {})
    /\ Goto(j, "ended")
    /\ UNCHANGED <<exclusive, shared, falseRefusal>>

\* A normal end, an interrupt and a crash look the same: the descriptor closes and the kernel
\* drops the lock.
Ends(p) ==
    /\ pc[p] \in {"blocked", "checked", "waiting", "looking"}
    /\ exclusive' = exclusive \ {p}
    /\ shared' = shared \ {p}
    /\ Goto(p, "ended")
    /\ UNCHANGED <<falseRefusal, falseWarning>>

Terminated ==
    /\ \A p \in Procs : pc[p] \in {"refused", "timed_out", "ended"}
    /\ UNCHANGED vars

Next ==
    \/ \E w \in Waits :
        \/ WaitClaims(w)
        \/ WaitIsBlocked(w)
        \/ WaitFindsOnlyProbes(w)
        \/ WaitIsRefused(w)
        \/ WaitRetries(w)
        \/ WaitTimesOut(w)
    \/ \E j \in Joins : JoinLooks(j) \/ JoinWarns(j)
    \/ \E p \in Procs : Ends(p)
    \/ Terminated

\* Every process keeps going, and a wait that finds the lock free again and again takes it.
Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ \A j \in Joins : WF_vars(JoinLooks(j) \/ JoinWarns(j)) /\ WF_vars(Ends(j))
    /\ \A w \in Waits :
        /\ SF_vars(WaitClaims(w))
        /\ WF_vars(WaitIsBlocked(w) \/ WaitFindsOnlyProbes(w) \/ WaitIsRefused(w)
                   \/ WaitRetries(w) \/ WaitTimesOut(w))

OneWaitPerAlias ==
    /\ Cardinality(exclusive) <= 1
    /\ \A w \in Waits : (pc[w] = "waiting") <=> (w \in exclusive)

NoFalseRefusal == ~falseRefusal
NoFalseWarning == ~falseWarning

NoLockLeftBehind ==
    \A p \in Procs : pc[p] \in {"start", "blocked", "refused", "timed_out", "ended"}
        => p \notin (exclusive \cup shared)

\* Two waits could pass the shared lock back and forth forever if they stayed exactly in step.
\* The sleep between attempts is far longer than the check, so the lock has no shared holder
\* again and again. That is the assumption on the left.
EveryWaitGetsAnAnswer ==
    []<>(shared = {}) =>
        \A w \in Waits : (pc[w] = "start") ~> (pc[w] \in {"waiting", "refused", "timed_out", "ended"})

====
