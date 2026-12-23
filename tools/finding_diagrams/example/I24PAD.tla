---- MODULE I24PAD ----
\* Abstraction of lease-client issue #24 (wait_lost() returns Held): the
\* holder task's exit vs. a caller thread in wait_lost(), one session.
\* Symmetric in threads, so the cfg keeps SYMMETRY SymKeysThreads.
EXTENDS MC, PADSynth

S == CHOOSE s \in Sess : TRUE

TaskStr ==
    LET d == drv[S] IN
    CASE d.mode # "hold"     -> "task: not started"
      [] d.pc \in RunPcs    -> "task: running"
      [] d.pc = "done"      -> "task: finished" \o (IF d.result = "Died" THEN " (died)" ELSE "")
      [] OTHER              -> "task: exiting" \o (IF d.result = "Died" THEN " (died)" ELSE "")

WatchStr ==
    "watch: " \o (IF watch[S].val = "Held" THEN "Held" ELSE "ended")
              \o (IF watch[S].closed THEN ", sender dropped" ELSE "")

PcName(pc) ==
    CASE pc = "changed" -> "in changed().await"
      [] pc = "check"   -> "loop head: re-read watch"
      [] pc = "stWatch" -> "status(): read watch"
      [] pc = "stFin"   -> "status(): read finished bit"

Busy == {t \in Thread : thr[t].op = "wait_lost"}
WaiterStr ==
    "wait_lost: " \o
    (IF Busy # {} THEN PcName(thr[CHOOSE t \in Busy : TRUE].pc)
     ELSE IF "WaitLostHeld" \in flags THEN "RETURNED Held"
     ELSE IF \E t \in Thread : thr[t].out # "none" THEN "returned (not Held)"
     ELSE "not called")

Alpha == TaskStr \o "\\n" \o WatchStr \o "\\n" \o WaiterStr

LExit  == "task exit step"
LDie   == "task dies"
LHold  == "task/driver step"
LWait  == "wait_lost step"
LFault == "store fault"
LEnv   == "acquire/store/time"
Labels == {LExit, LDie, LHold, LWait, LFault, LEnv}
AL(l) ==
    CASE l = LExit  -> MCHolderExitStep(S)
      [] l = LDie   -> MCHolderDies(S)
      [] l = LHold  -> \/ MCDrvPerformDone(S) \/ MCDrvPerformTimeout(S) \/ MCDrvBackoffDone(S)
                       \/ MCDrvWake(S) \/ MCHolderInit(S) \/ MCHolderBeat(S)
                       \/ MCHolderRecvRelease(S) \/ MCHolderRecvReleaseInner(S)
      [] l = LWait  -> \E t \in Thread : \/ MCWaitLostBegin(t, S) \/ MCWaitLostChanged(t)
                                         \/ MCWaitLostCheck(t) \/ MCWaitLostStatusWatch(t)
                                         \/ MCWaitLostStatusFinish(t)
      [] l = LFault -> \/ MCStoreAnswerFatal(S) \/ MCLoseResponse(S) \/ MCDelayRequest(S)
      [] l = LEnv   -> \/ \E c \in Client, k \in Key, w \in AcquireWaits : MCAcquireStart(c, k, w)
                       \/ StoreProc(S) \/ MCTick

Bad == Busy = {} /\ "WaitLostHeld" \in flags

TrackN == SynthNodes("D24", Alpha, Bad)
TrackE == SynthEdges("D24", Alpha, Labels, AL)
Report == SynthWrite("D24")
====
