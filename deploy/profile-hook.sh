if [ -x /opt/ifz-lobby/deploy/start.sh ]; then
    /opt/ifz-lobby/deploy/start.sh >>/opt/ifz-lobby/startup.log 2>&1
fi
