systemctl --user stop 'screenrec-*-bench*.service'
systemctl --user reset-failed 'screenrec-*-bench*.service'
systemctl --user stop screenrec.service
systemctl --user disable screenrec.service
rm -f ~/.config/autostart/screenrec.desktop
sudo rm -f /etc/cron.d/screenrec-cleanup
rm -f ~/.config/systemd/user/screenrec.service
systemctl --user daemon-reload
sudo rm -rf /usr/local/libexec/screenrec/
sudo rm -rf /etc/screenrec/
rm -rf "${XDG_RUNTIME_DIR:?}/screenrec-video"
rm -rf ~/.local/state/screenrec
sudo rm -rf /var/log/screenrecordings/
rm -rf benchmark/cpu/results
rm -rf benchmark/ram/results
rm -rf benchmark/io/results
rm -rf benchmark/video/results

systemctl --user status 'screenrec.service'
