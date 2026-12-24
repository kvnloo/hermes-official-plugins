# Parallel search: evidence and limits

Load this to choose a shape or to explain one.

## What each rule rests on

| Rule in the skill | Source | Result |
|---|---|---|
| Several small teams | [Parallel agent teams](https://arxiv.org/abs/2611.09798) | With 100 agents, ten teams of ten beat 100 separate agents on 10 of 12 tasks, and beat one team of 100 on all 4 tasks tried |
| No manager | same, section 6 | Teams run by an assigning agent scored below flat teams and separate agents at every budget, on 3 tasks |
| Hand on only the best files | [Swarm scaling laws](https://www.paradigm.xyz/writing/swarm-scaling-laws) | A fresh agent given the old workspace made no structural breakthrough; given only the code file it did in 27.8% of runs |
| Do the reset in a script, not in advice | same | A skill that only told agents to avoid getting stuck had no measurable effect |

## What it does not show

- Those runs were long: 12 hours per agent in the first study, and tens to hundreds of dollars per
  run in the second. A short run with 4 to 8 subagents is an extrapolation.
- The teams in the first study had ten agents. Smaller sizes were tested less, and the best size
  varied by task.
- The two studies disagree about sharing. The first found that teammates gain from a shared board. In
  the second, agents that shared only their best solution did best, on a small sample that was not
  statistically significant. `--size 1` gives separate relays with no board.
- The second study used mostly one optimization problem, and says resets suit neither long proofs nor
  work with expensive setup.
- Both need a scorer. Without one, picking the best result is its own problem.

## Choosing a shape

| Situation | Shape |
|---|---|
| Unsure it is worth it | one agent, then stop or continue |
| Small budget, one obvious approach to escape | `--teams 4 --size 1` |
| Room for 8 at once, partial results help teammates | `--teams 2 --size 4` |
| More budget | add teams before growing a team past ten |

## The shape as a graph

Each team is a loop: workers write scored results to a board, the scorer checks their files, and only
the best files feed the next leg. No edge joins two teams until the final pick.

```
          +-> team 1: [workers <-> board] -> scorer -> best files -+
problem --+        ^------- next leg, best files only -------'     +-> pick best -> review
          +-> team 2: the same, never connected to team 1 ---------+
```

[AODL](https://github.com/kvnloo/aodl), a small language for describing agent graphs by this skill's
author, can state this shape with its limits (teams, legs, who may see what) and check it. The skill
does not need or install it.
