#!/bin/bash

# Deleting a veth sends RTM_NEWLINK (down) and RTM_DELLINK less than 2 ms
# apart, and NetworkManager refreshes the IPv4 routes for both. 20000 local
# routes make the route dump slow enough for the second refresh to start while
# the first is still running, so both happen in one batch.

set -e

ip link add nmrepro-ipvs type dummy
for i in $(seq 0 19999); do
    echo "address add 198.18.$((i / 250)).$((i % 250 + 1))/32 dev nmrepro-ipvs"
done | ip -batch -

ip netns add nmrepro
for i in $(seq 1 100); do
    ip link add nmrepro-v$i type veth peer name nmrepro-p$i netns nmrepro
    ip link set nmrepro-v$i up
    ip -n nmrepro link set nmrepro-p$i up
done
sleep 2

for i in $(seq 1 100); do
    ip link delete nmrepro-v$i
    sleep 0.1
done
sleep 1
