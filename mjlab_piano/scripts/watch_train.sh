#!/usr/bin/env bash
# Sparse milestone watcher for the formal 1024-env PPO run (runs ON Jetson).
# Iteration number is extracted with a regex (ANSI bold codes shift awk fields).
tail -n +1 -f ~/mjlab_piano/logs/piano_formal_1024.log | awk '
/Learning iteration/ { if (match($0, /iteration [0-9]+/)) it = substr($0, RSTART+10, RLENGTH-10)+0 }
/Mean reward/ { if (it%50==0 || it==499) { print "iter " it ": " $0; fflush() } }
/nefc overflow/ { if (!ovf) { print "ALERT: nefc overflow recurred (njmax still too small)"; ovf=1; fflush() } }
/THROUGHPUT_RESULT/ { print "DONE: " $0; fflush(); exit }
/Traceback|RuntimeError|out of memory|CUDA error/ { print "ALERT: " $0; fflush(); exit }
'