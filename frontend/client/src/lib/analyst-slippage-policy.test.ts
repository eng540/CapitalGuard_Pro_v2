import {describe, expect, it} from 'vitest';
import {indicativeSlippageBand, priceInsideSlippageBand, validSlippagePct} from './analyst-trade-flow';

describe('MARKET slippage input and exact bounds', () => {
  it.each(['0','0.009999','1.000001','10','99.9','-0.1','1e-2'])('rejects %s', pct=>expect(validSlippagePct(pct)).toBe(false));
  it.each(['0.01','0.100000','1.00'])('accepts %s', pct=>expect(validSlippagePct(pct)).toBe(true));
  it('accepts both signed boundary prices and rejects immediately outside', () => {
    const band=indicativeSlippageBand('100','1.00')!;
    expect(band).toEqual({min:'99',max:'101'});
    expect(['99','101','98.999999','101.000001'].map(price=>priceInsideSlippageBand(price,band))).toEqual([true,true,false,false]);
  });
});
