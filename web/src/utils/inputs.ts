// Never coerce an omitted field to zero or substitute a default for an invalid value.
export const isPositive = (value: string) => Number.isFinite(Number(value)) && Number(value) > 0;
export const isFraction = (value: string) => isPositive(value) && Number(value) <= 1;
