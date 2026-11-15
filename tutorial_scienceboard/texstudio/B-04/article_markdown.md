1. Press Ctrl+Alt+T to open a terminal window.
2. Enter the following command and press Enter:
```bash
cat << 'EOF' >> /home/user/atelier/refs.bib

@article{avagyan2018new,
  title={A new method in the problem of three cubes},
  author={Avagyan, Armen and Dallakyan, Gurgen},
  journal={arXiv preprint arXiv:1802.06776},
  year={2018}
}
EOF
```

Alternative:
1. Open `/home/user/atelier/refs.bib` in any text editor.
2. Append the following BibTeX entry to the end of the file and save:
```bibtex

@article{avagyan2018new,
  title={A new method in the problem of three cubes},
  author={Avagyan, Armen and Dallakyan, Gurgen},
  journal={arXiv preprint arXiv:1802.06776},
  year={2018}
}
```
