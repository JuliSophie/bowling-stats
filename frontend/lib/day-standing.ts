export type DayStanding = {
  readonly wins: number;
  readonly totalPins: number;
};

export function sameDayStanding(left: DayStanding, right: DayStanding): boolean {
  return left.wins === right.wins && left.totalPins === right.totalPins;
}

export function dayLeaders<T extends DayStanding>(players: readonly T[]): readonly T[] {
  const first = players[0];
  return first ? players.filter((player) => sameDayStanding(player, first)) : [];
}

export function dayRank(player: DayStanding, players: readonly DayStanding[]): number {
  return players.findIndex((other) => sameDayStanding(other, player)) + 1;
}
