"""Noticing operating problems and answering them (자동 대응).

  failure    why a run failed, for what may follow
  jobconfig  what a run deployed besides the images
  events     ops_events: a problem opens, goes on, ends
  detect     looks at the database for problems that make no noise (a server gone quiet, a deploy that never ends)
  report     what an agent says about its server, cleaned, with the little that is remembered of it
  health     looks at those reports: containers, disks, memory, certificates, host keys
  rules      the built-in rules and what people changed on them
  actions    decides what each event leads to, and does it through the runner and notify
  loop       one background loop, one instance at a time

Events of a run are written in the commit that ends the run; everything else is found by the loop.
"""
