/**
 * Seat + vision demo entry (scaffold).
 * Decide / navigate / evidence: next items on seat_demos_vision_utility.plan.md
 */
import { ComputerEngine } from "@useapron/client";

function requireEnv(name: string): string {
  const v = process.env[name]?.trim();
  if (!v) {
    console.error(`missing env ${name} (see demos/seat-vision/.env.example)`);
    process.exit(1);
  }
  return v;
}

async function main(): Promise<void> {
  const baseUrl =
    process.env.COMPUTER_GATEWAY_URL?.trim() || "http://localhost:9000";
  const token = requireEnv("COMPUTER_API_TOKEN");

  // Prove packages resolve; full lease + runSeatPolicyLoop comes with demo1-decide.
  const engine = new ComputerEngine({
    baseUrl,
    token,
    agentId: "demo-seat-vision",
  });

  console.log("apron-demo-seat-vision scaffold OK");
  console.log(`  gateway: ${baseUrl}`);
  console.log(`  engine:  ${engine.constructor.name}`);
  console.log(
    "Next: implement SeatDecider + navigateToUrl (plan todo demo1-decide).",
  );
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
