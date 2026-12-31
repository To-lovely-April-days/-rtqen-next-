package localgoose

import "golang.org/x/sys/unix"

func listProcs() []proc {
	all, err := unix.SysctlKinfoProcSlice("kern.proc.all")
	if err != nil {
		return nil
	}
	out := make([]proc, 0, len(all))
	for i := range all {
		p := &all[i]
		if p.Proc.P_stat == 5 { // SZOMB：已经退了，只是还没人收
			continue
		}
		out = append(out, proc{int(p.Proc.P_pid), int(p.Eproc.Ppid), p.Proc.P_starttime.Nano()})
	}
	return out
}
