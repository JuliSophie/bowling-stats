import assert from 'node:assert/strict';
import test from 'node:test';

import { dayLeaders, dayRank } from './day-standing.ts';

test('equal wins and pins share first place instead of creating a second-place loser', () => {
  const players = [
    { name: 'Chris', wins: 1, totalPins: 231 },
    { name: 'Sophie', wins: 1, totalPins: 231 },
    { name: 'Other', wins: 0, totalPins: 200 },
  ];

  assert.deepEqual(dayLeaders(players).map((player) => player.name), ['Chris', 'Sophie']);
  assert.deepEqual(players.map((player) => dayRank(player, players)), [1, 1, 3]);
});

test('equal pin totals do not tie players with different game wins', () => {
  const players = [
    { name: 'Chris', wins: 2, totalPins: 231 },
    { name: 'Sophie', wins: 1, totalPins: 231 },
  ];

  assert.deepEqual(dayLeaders(players).map((player) => player.name), ['Chris']);
  assert.deepEqual(players.map((player) => dayRank(player, players)), [1, 2]);
});
