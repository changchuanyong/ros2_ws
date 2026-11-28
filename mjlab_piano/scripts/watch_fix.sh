#!/usr/bin/env bash
# Watch the fixed-reward 20-iter formal run. EVAL_AT_ITER lines are flushed by
# train_and_eval.py at every checkpoint (it 0,5,10,15,19), so they are the reliable
# progress signal (rsl_rl iteration lines are block-buffered when redirected).
tail -n +1 -f ~/mjlab_piano/logs/piano_fix_1024.log | awk '
/SAMPLING/ { print "START: " $0; fflush() }
/EVAL_AT_ITER/ { print $0; fflush() }
/EARLY_STOP/ { print "EARLY_STOP: " $0; fflush() }
/THROUGHPUT_RESULT/ { print "DONE: " $0; fflush(); exit }
/nefc overflow/ { if (!ovf) { print "ALERT: nefc overflow recurred"; ovf=1; fflush() } }
/Traceback|RuntimeError|out of memory|CUDA error|AttributeError|KeyError/ { print "ALERT: " $0; fflush(); exit }
'